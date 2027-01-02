"""Offline E2E tests for seam v0.1.7:
1. True zero-seam visual rollover in `host.mjs`: strips Part N dead composer chrome on archive
   AND suppresses Part N+1 repeated Claude/Codex startup splash banners.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

from seam.config import discover_seam_host_command

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


def test_v017_zero_seam_rollover_strips_dead_composer_and_suppresses_repeated_splash(tmp_path: Path):
    """Part 1 -> Part 2 seamless swap strips Part 1's dead input box/footer AND hides Part 2's repeated splash banner."""
    host_cmd = discover_seam_host_command()
    assert host_cmd is not None and host_cmd[-1].endswith("host.mjs")

    async def _run():
        ready_ev = asyncio.Event()
        scrollback_batches: list[list[str]] = []
        writer_holder: list[asyncio.StreamWriter] = []

        async def _on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer_holder.append(writer)
            try:
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    ev = json.loads(raw.decode("utf-8"))
                    if ev.get("type") == "ready":
                        ready_ev.set()
                    elif ev.get("type") == "save_scrollback":
                        scrollback_batches.append([_strip_ansi(x) for x in (ev.get("lines") or [])])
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
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        async def _send(cmd: dict) -> None:
            w = writer_holder[0]
            w.write((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
            await w.drain()

        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=10.0)
            # Part 1 prints real output followed by dead Claude composer chrome at the bottom
            p1_code = (
                "import time; "
                "print('PART1_REAL_WORK_DONE_123', flush=True); "
                "print('└ Interrupted · What should Claude do instead?', flush=True); "
                "print('──────────────────────────────', flush=True); "
                "print('> ', flush=True); "
                "print('──────────────────────────────', flush=True); "
                "print('  ▸▸ bypass permissions on (shift+tab to cycle)', flush=True); "
                "time.sleep(10)"
            )
            await _send(
                {
                    "type": "spawn_pty",
                    "engine": "claude",
                    "session_id": "cc_seamless_v017",
                    "part_index": 1,
                    "program": sys.executable,
                    "args": ["-u", "-c", p1_code],
                    "cwd": str(tmp_path),
                    "env": dict(os.environ),
                    "seamless_swap": False,
                }
            )
            await asyncio.sleep(1.3)

            # Part 2 prints repeated Claude Code welcome banner followed by real Part 2 continuation
            p2_code = (
                "import time; "
                "print(' ▛██▜  Claude Code v2.1.358', flush=True); "
                "print('       gpt-6.3-astra with max effort · API Usage Billing', flush=True); "
                "print('       D:\\\\dev', flush=True); "
                "print('', flush=True); "
                "print('❯ PART2_REAL_CONTINUATION_456', flush=True); "
                "print('PART2_TEST_PASSED_789', flush=True); "
                "time.sleep(10)"
            )
            await _send(
                {
                    "type": "spawn_pty",
                    "engine": "claude",
                    "session_id": "cc_seamless_v017",
                    "part_index": 2,
                    "program": sys.executable,
                    "args": ["-u", "-c", p2_code],
                    "cwd": str(tmp_path),
                    "env": dict(os.environ),
                    "seamless_swap": True,
                    "divider_label": "Part 1 → Part 2 · 上下文已刷新",
                }
            )
            # Wait for staging swap to promote Part 2
            deadline = time.monotonic() + 7.0
            while len(scrollback_batches) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.15)
            assert len(scrollback_batches) >= 1
            p1_archived = "\n".join(scrollback_batches[0])
            assert "PART1_REAL_WORK_DONE_123" in p1_archived
            assert "Part 1 → Part 2" in p1_archived
            # Dead composer chrome MUST be stripped from archived Part 1!
            assert "bypass permissions on" not in p1_archived
            assert "What should Claude do instead?" not in p1_archived

            await asyncio.sleep(0.6)
            await _send({"type": "quit"})
            await asyncio.wait_for(proc.wait(), timeout=8.0)
            assert len(scrollback_batches) >= 2
            p2_archived = "\n".join(scrollback_batches[1])
            assert "PART2_REAL_CONTINUATION_456" in p2_archived
            # Repeated Claude splash banner MUST be suppressed from Part 2!
            assert "Claude Code v2.1.358" not in p2_archived
            assert "API Usage Billing" not in p2_archived
        finally:
            if proc.returncode is None:
                proc.kill()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())
