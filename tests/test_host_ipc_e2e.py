"""Offline E2E test verifying the real Node ConPTY + @xterm/headless split-pane host IPC lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from seam.config import discover_seam_host_command


def test_e2e_split_pane_host_ipc_and_real_conpty(tmp_path: Path):
    host_cmd = discover_seam_host_command()
    assert host_cmd is not None, "Split-pane host must be installed and discoverable"

    async def _run():
        events: list[dict] = []
        ready_ev = asyncio.Event()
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
            await _send(
                {
                    "type": "launcher_data",
                    "cwd": str(tmp_path),
                    "codex": {
                        "installed": True,
                        "version": "codex-cli 0.180.0",
                        "model": "gpt-6.3-astra",
                        "isolated_dir": str(tmp_path / "codex_home"),
                        "recent_sessions": [],
                    },
                    "claude": {
                        "installed": True,
                        "version": "2.1.358",
                        "model": "gpt-6.3-astra",
                        "isolated_dir": str(tmp_path / "claude_home"),
                        "recent_sessions": [],
                    },
                }
            )
            await asyncio.sleep(0.15)
            # Spawn a real ConPTY child process via @lydell/node-pty & push HUD update
            await _send(
                {
                    "type": "spawn_pty",
                    "engine": "codex",
                    "session_id": "cx_test_0001",
                    "part_index": 1,
                    "program": sys.executable,
                    "args": ["-c", "import time; print('SEAM_CONPTY_HELLO'); time.sleep(0.2)"],
                    "cwd": str(tmp_path),
                    "env": dict(os.environ),
                    "initial_input": None,
                }
            )
            await _send(
                {
                    "type": "hud_update",
                    "engine": "codex",
                    "session_id": "cx_test_0001",
                    "title": "ConPTY 冒烟验证",
                    "part_index": 1,
                    "stage": "running",
                    "api_calls": 12,
                    "soft_calls": 85,
                    "input_tokens": 48_000,
                    "soft_tokens": 215_000,
                    "cache_pct": 95,
                    "auto_used": 0,
                    "auto_max": 5,
                    "dlp_guard": True,
                    "redacted_hits": 2,
                    "ws_connected": True,
                    "parts_chain": [{"part_index": 1, "thread_id": "thr_1", "status": "active", "api_calls": 12}],
                    "notice": "",
                    "elapsed_sec": 3,
                }
            )
            await asyncio.wait_for(exited_ev.wait(), timeout=10.0)
            await _send({"type": "quit"})
            await asyncio.wait_for(proc.wait(), timeout=8.0)
            stderr_txt = (await proc.stderr.read()).decode("utf-8", errors="replace") if proc.stderr else ""
            assert proc.returncode == 0, f"host exited with {proc.returncode}, stderr={stderr_txt}"
            assert any(e.get("type") == "ready" for e in events)
            assert any(e.get("type") == "pty_exited" and e.get("exit_code") == 0 for e in events)
        finally:
            if proc.returncode is None:
                proc.kill()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())
