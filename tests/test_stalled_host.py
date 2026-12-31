"""A terminal host can block in native code. It stays alive, but nothing it is sent is ever read."""
import asyncio
import json
import sys

from seam import desktop
from seam.desktop import Broker

HUNG = "import time; time.sleep(600)"
ECHO = """import json, sys
for line in sys.stdin:
    if json.loads(line)["type"] == "ping":
        print(json.dumps({"id": "", "type": "pong"}), flush=True)
"""


def scripted(monkeypatch, *scripts):
    """Replace the next terminal hosts with small processes, in order."""
    real, queue = asyncio.create_subprocess_exec, list(scripts)

    async def spawn(*args, **kw):
        return await real(sys.executable, "-u", "-c", queue.pop(0), **kw)

    monkeypatch.setattr(desktop.asyncio, "create_subprocess_exec", spawn)


async def finish(b):
    for job in b.jobs:
        job.cancel()
    await asyncio.gather(*b.jobs, return_exceptions=True)
    for host in b.hosts:
        if host.returncode is None:
            host.kill()
        await host.wait()


def test_new_terminal_skips_a_stalled_host(tmp_path, monkeypatch):
    async def run():
        b = Broker(tmp_path)
        b.executable = "unused"
        scripted(monkeypatch, HUNG, ECHO)
        hung = await b.new_host()
        try:
            chosen = await b.pick_host()
            assert chosen is not hung and hung.returncode is None
            await asyncio.sleep(1.1)
            assert await b.pick_host() is chosen
            assert len(b.hosts) == 2
        finally:
            await finish(b)
    asyncio.run(run())


def test_reopening_while_the_old_terminal_closes_keeps_the_new_one(tmp_path):
    class Input:
        def __init__(self):
            self.sent, self.gate = [], asyncio.Event()

        def write(self, data):
            self.sent.append(json.loads(data))

        async def drain(self):
            await self.gate.wait()

    class Host:
        returncode = None

        def __init__(self):
            self.stdin = Input()

    class Supervisor:
        closed = False

        async def close(self):
            self.closed = True

    async def run():
        b = Broker(tmp_path)
        old, new, before, after = Host(), Host(), Supervisor(), Supervisor()
        b.tasks["t"] = {"id": "t", "state": "idle", "engine": "codex"}
        b.owners["t"], b.supervisors["t"] = old, before
        closing = asyncio.create_task(b.stop("t", None))
        await asyncio.sleep(.05)
        b.tasks["t"] = {"id": "t", "state": "starting", "engine": "codex"}
        b.owners["t"], b.supervisors["t"] = new, after
        old.stdin.gate.set()
        await closing
        assert b.owners["t"] is new and b.supervisors["t"] is after
        assert before.closed and not after.closed
        assert [m["type"] for m in old.stdin.sent] == ["stop"] and not new.stdin.sent
    asyncio.run(run())
