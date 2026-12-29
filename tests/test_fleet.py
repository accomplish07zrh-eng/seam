import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from seam.desktop import Broker
from seam.isolation import load_credentials
from seam.vault import migrate


@pytest.mark.skipif(os.name!="nt", reason="DPAPI")
def test_vault_and_queue(tmp_path):
    async def run():
        path = tmp_path / "secrets.json"
        path.write_text('{"api_key":"secret-demo"}')
        migrate(tmp_path)
        assert "secret-demo" not in path.read_text()
        assert load_credentials(tmp_path).api_key == "secret-demo"
        broker = Broker(tmp_path)
        tid = broker.add(dict(engine="cmd",cwd=str(tmp_path),title="queued-private"))
        await broker.close()
        assert "queued-private" not in (tmp_path/"studio.json").read_text()
        broker = Broker(tmp_path)
        await broker.start()
        try:
            assert broker.tasks[tid]["title"] == "queued-private"
            await broker.queue.join()
            assert not broker.studio.queue
        finally:
            await broker.close()
    asyncio.run(run())


def test_sixteen_lose_only_one_group(tmp_path,monkeypatch):
    monkeypatch.setattr("seam.desktop.memory",lambda:{})
    async def run():
        b = Broker(tmp_path)
        await b.start()
        try:
            ids = [b.add(dict(cwd=str(tmp_path),engine="cmd" if os.name=="nt" else "shell")) for _ in range(16)]
            await b.queue.join()
            while not all(t.get("pid") for t in b.tasks.values()):
                await asyncio.sleep(.1)
            assert len(b.hosts)==4
            pids = [b.tasks[i]["pid"] for i in ids]
            b.hosts[0].kill()
            while len(b.hosts)!=3:
                await asyncio.sleep(.1)
            assert [t["state"] for t in b.tasks.values()].count("failed")==4
            assert all(b.tasks[i]["pid"]==pid for i,pid in zip(ids[4:],pids[4:]))
            class Window:
                closed = False
                async def send_str(self, data):
                    if "still_alive" in data:
                        self.ok = True
            w = Window()
            await b.watch(w,[ids[-1]])
            await b.send(ids[-1],type="send_pty_input",text="echo still_alive\r")
            while not getattr(w,"ok",False):
                await asyncio.sleep(.1)
        finally:
            await b.close()
    asyncio.run(asyncio.wait_for(run(),25))
