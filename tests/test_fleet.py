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

from seam import projects


def repo(tmp_path):
    root = tmp_path/"repo"
    root.mkdir()
    projects.git(root,"init","-q")
    projects.git(root,"config","user.name","Tester")
    projects.git(root,"config","user.email","demo@example.invalid")
    (root/"source.txt").write_text("base")
    projects.git(root,"add",".")
    projects.git(root,"commit","-qm","base")
    return root


def test_worktrees_and_dependencies(tmp_path,monkeypatch):
    root = repo(tmp_path)
    class Client:
        closed = False
        async def send_json(self, m):
            self.last = m

    async def run():
        monkeypatch.setattr("seam.desktop.memory",lambda:{})
        b = Broker(tmp_path)
        await b.start()
        try:
            c=Client()
            await b.dispatch(c,dict(type="new",cwd=str(root),engine="cmd" if os.name=="nt" else "shell",count=3,
                                    mode="isolated",serial=True))
            await asyncio.wait_for(b.queue.join(),10)
            a,x,y = b.tasks.values()
            assert x["state"]==y["state"]=="queued" and a["branch"].startswith("seam/")
            assert len({t["plan"]["port"] for t in b.tasks.values()})==3
            await b.stop(a["id"],"completed")
            while not x.get("pid"):
                await asyncio.sleep(.1)
            await b.dispatch(c,dict(type="release",id=y["id"]))
            while not y.get("pid"):
                await asyncio.sleep(.1)
            for task in (x,y):
                (Path(task["cwd"])/"extra").write_text("edit")
                (Path(task["cwd"])/"source.txt").write_text("changed")
                assert Path(projects.lane_env(tmp_path,task["id"],task["plan"])["TMP"]).exists()
            assert projects.inspect_tasks([x,y])[x["id"]]["conflicts"]==["extra","source.txt"]
            assert not projects.git(root,"status","--porcelain")
        finally:
            await b.close()
    asyncio.run(asyncio.wait_for(run(),20))

def test_search_and_editor(tmp_path,monkeypatch):
    from seam.desktop import search_segments, open_editor, git_diff
    root = repo(tmp_path)
    (root/"handoffs").mkdir()
    (root/"handoffs/part-002.md").write_text("Fix TEST_SEARCH")
    assert "part-002" in search_segments(root,"test_search")
    assert "part-002.md" in git_diff(root)
    seen = []
    monkeypatch.setattr("shutil.which",lambda _: "code")
    monkeypatch.setattr("subprocess.Popen",lambda args,**kw:seen.append(args))
    open_editor(root,"source.txt:12:4","code")
    assert seen[0][-1].endswith("source.txt:12:4")
    with pytest.raises(ValueError):
        open_editor(root,"../elsewhere","code")

def test_night_profile_and_retry(tmp_path,monkeypatch):
    from seam.night import options, hold, sample, profile_path
    from seam.desktop import save_connection,connections
    from seam.proxy import SeamLoopbackProxy
    from types import SimpleNamespace
    from time import time
    prefs=options(dict(night=True))
    assert "内存" in hold(prefs,dict(free=2048,available=4000),tmp_path)
    assert not hold(prefs,dict(free=4096,available=4000),tmp_path)
    assert sample([os.getpid()],{})[0][os.getpid()]["rss"]>0
    monkeypatch.setenv("SEAM_CLAUDE_API_KEY","another-key")
    home=profile_path(tmp_path,"night")
    save_connection(home,dict(engine="codex",url="https://local.test",key="test-key"),False)
    assert [r["configured"] for r in connections(home,False)]==[True,False,False]
    with pytest.raises(ValueError):
        profile_path(tmp_path,"../invalid")
    proxy=SeamLoopbackProxy(load_credentials(home,inherit=False))
    proxy._http_status(SimpleNamespace(status=429,headers={"Retry-After":"90"}))
    assert 88 < proxy.telemetry.retry_after-time() <=90
    proxy._http_status(SimpleNamespace(status=200,headers={}))
    assert proxy.telemetry.retry_after==0
