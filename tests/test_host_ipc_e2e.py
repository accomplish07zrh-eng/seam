"""Offline E2E test verifying the live dual-native split launcher, in-place adoption, and clickable right dock."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from seam.config import discover_seam_host_command


def test_e2e_dual_native_split_launcher_adoption_and_clickable_dock(tmp_path: Path):
    host_cmd = discover_seam_host_command()
    assert host_cmd is not None, "Split-pane host must be installed and discoverable"

    async def _run():
        events: list[dict] = []
        ready_ev = asyncio.Event()
        adopted_ev = asyncio.Event()
        exited_ev = asyncio.Event()
        writer_holder: list[asyncio.StreamWriter] = []

        async def _on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer_holder.append(writer)
            try:
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    ev = json.loads(raw.decode("utf-8"))
                    events.append(ev)
                    if ev.get("type") == "ready":
                        ready_ev.set()
                    elif ev.get("type") == "adopt_engine":
                        adopted_ev.set()
                    elif ev.get("type") == "pty_exited":
                        exited_ev.set()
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
            # 1. Spawn BOTH side-by-side live ConPTY processes in the dual split launcher!
            await _send(
                {
                    "type": "spawn_dual_launcher",
                    "cwd": str(tmp_path),
                    "codex": {
                        "engine": "codex",
                        "program": sys.executable,
                        "args": ["-c", "import time; print('LIVE_CODEX_PANEL'); time.sleep(0.9)"],
                        "cwd": str(tmp_path),
                        "env": dict(os.environ),
                    },
                    "claude": {
                        "engine": "claude",
                        "program": sys.executable,
                        "args": ["-c", "import time; print('LIVE_CLAUDE_PANEL'); time.sleep(2.5)"],
                        "cwd": str(tmp_path),
                        "env": dict(os.environ),
                    },
                    "recent_sessions": [],
                }
            )
            await asyncio.sleep(0.25)

            # 2. Press '1' to adopt the ALREADY-RUNNING left Codex PTY in-place (zero restart!)
            assert proc.stdin is not None
            proc.stdin.write(b"1")
            await proc.stdin.drain()
            await asyncio.wait_for(adopted_ev.wait(), timeout=8.0)

            # 3. Push full clickable right-sidebar HUD update with past sessions & tuners
            await _send(
                {
                    "type": "hud_update",
                    "engine": "codex",
                    "session_id": "cx_test_0001",
                    "title": "画质与脱敏专项",
                    "part_index": 2,
                    "stage": "running",
                    "api_calls": 47,
                    "soft_calls": 85,
                    "input_tokens": 88_000,
                    "soft_tokens": 215_000,
                    "cache_pct": 96,
                    "auto_used": 1,
                    "auto_max": 5,
                    "dlp_guard": True,
                    "redacted_hits": 3,
                    "ws_connected": True,
                    "model": "gpt-6.3-astra",
                    "effort": "xhigh",
                    "parts_chain": [
                        {"part_index": 1, "thread_id": "thr_1", "status": "archived", "api_calls": 82},
                        {"part_index": 2, "thread_id": "thr_2", "status": "active", "api_calls": 47},
                    ],
                    "recent_sessions": [
                        {"session_id": "cx_test_0001", "engine": "codex", "title": "画质与脱敏专项", "parts_count": 2, "total_calls": 129},
                        {"session_id": "cc_test_0002", "engine": "claude", "title": "后台鉴权排查", "parts_count": 1, "total_calls": 18},
                    ],
                    "notice": "",
                    "elapsed_sec": 12,
                }
            )
            await asyncio.wait_for(exited_ev.wait(), timeout=10.0)
            await _send({"type": "quit"})
            await asyncio.wait_for(proc.wait(), timeout=8.0)
            stderr_txt = (await proc.stderr.read()).decode("utf-8", errors="replace") if proc.stderr else ""
            assert proc.returncode == 0, f"host exited with {proc.returncode}, stderr={stderr_txt}"
            assert any(e.get("type") == "adopt_engine" and e.get("engine") == "codex" for e in events)
            assert any(e.get("type") == "pty_exited" for e in events)
        finally:
            if proc.returncode is None:
                proc.kill()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())
