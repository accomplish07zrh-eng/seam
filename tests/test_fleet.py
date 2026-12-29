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

def test_integration_review_gate(tmp_path):
    root=repo(tmp_path)
    plan=dict(projects.project(root),mode="worktree")
    tasks=[]
    for tid,name in [("one","a.txt"),("two","b.txt"),("three","a.txt")]:
        cwd=Path(projects.prepare(tmp_path,tid,plan))
        tasks.append(dict(cwd=str(cwd),plan=plan,id=tid,title=tid))
        (cwd/name).write_text(tid)
        with pytest.raises(ValueError,match="请先提交"):
            projects.integrate(tmp_path,tasks,"","dirty",os.environ)
        projects.git(cwd,"add",".")
        projects.git(cwd,"commit","-qm",tid)
    good=projects.integrate(tmp_path,tasks[:2],'python -c "import pathlib; assert pathlib.Path(\'b.txt\').exists()"',"good",os.environ)
    assert good["passed"], good
    assert projects.git(root,"rev-parse","HEAD")==plan["base"]
    local=tmp_path/"remote.git"
    projects.git(root,"init","--bare",str(local))
    projects.git(root,"remote","add","origin",str(local))
    projects.push_verified(good)
    assert projects.git(local,"rev-parse",good["branch"])==good["head"]
    bad=projects.integrate(tmp_path,tasks[:2],'python -c "raise SystemExit(8)"',"bad",os.environ)
    assert not bad["passed"] and "退出码 8" in bad["log"]
    with pytest.raises(ValueError):
        projects.push_verified(bad)
    conflict=projects.integrate(tmp_path,tasks,"echo should_not_run","conflict",os.environ)
    assert not conflict["passed"] and "three" in conflict["log"] and "should_not_run" not in conflict["log"]

def test_auto_review_once_and_layout(tmp_path,monkeypatch):
    root=repo(tmp_path)
    class Client:
        closed=False
        async def send_json(self,msg):
            self.msg=msg
    async def run():
        b=Broker(tmp_path)
        a,c=Client(),Client()
        b.scopes={a:"project#1",c:"project#2"}
        await b.dispatch(a,dict(type="layout",sidebar=False))
        await b.dispatch(c,dict(type="layout",sidebar=True))
        assert b.studio.layouts["project#1"]["sidebar"] is False
        await b.dispatch(c,dict(type="new",cwd=str(root),engine="cmd",mode="worktree",testCommand="echo demo"))
        tid=c.msg["id"]
        b.maybe_review()
        assert not b.verifying
        task=b.tasks[tid]
        work=Path(projects.prepare(tmp_path,tid,task["plan"]))
        task["cwd"]=str(work)
        (work/"source.txt").write_text("new")
        projects.git(work,"commit","-qam","edit")
        await b.stop(tid,"completed")
        b.maybe_review()
        assert b.verifying and not b.studio.plans
        await b.jobs[-1]
        assert b.integration["passed"]
        await b.close()
        restored=Broker(tmp_path)
        assert restored.integration["passed"] and not restored.studio.plans
        await restored.close()
    asyncio.run(run())


def test_night_host_crash_exact_resume(tmp_path,monkeypatch):
    from test_studio import entry
    from seam.desktop import DesktopSupervisor
    from seam.config import BinaryInfo
    import sys
    ids=[]
    def mock_spawn(self,*args,**kwargs):
        ids.append(kwargs["resume_native_id"])
        return dict(engine_home=str(tmp_path),cwd=str(tmp_path),program=sys.executable,env=dict(os.environ),
                    args=["-u","-c","print('ready');input()"])
    monkeypatch.setattr(DesktopSupervisor,"_build_native_spawn_spec",mock_spawn)
    monkeypatch.setattr("seam.desktop.memory",lambda:{})
    async def run():
        b=Broker(tmp_path)
        b.binaries=(BinaryInfo("codex","fake","0","mock"),)*3
        b.studio.options.update(night=True,retries=1)
        b.prefs.update(night=True,retries=1)
        saved=entry(tmp_path,tmp_path)
        b.studio.track(saved,3,"native-1")
        await b.start()
        try:
            tid=b.add(dict(sid=saved["sid"]))
            while not b.tasks[tid].get("pid"):
                await asyncio.sleep(.1)
            previous=b.tasks[tid]["pid"]
            b.hosts[0].kill()
            while not b.tasks[tid].get("pid") or previous==b.tasks[tid]["pid"]:
                await asyncio.sleep(.1)
            assert ids==["native-1","native-1"]
            assert b.tasks[tid]["attempts"]==1
            b.hosts[0].kill()
            await asyncio.sleep(4)
            assert b.tasks[tid]["state"]=="failed" and len(ids)==2
        finally:
            await b.close()
    asyncio.run(asyncio.wait_for(run(),22))

def test_batch_prompt_is_automatic_and_only_once(tmp_path):
    from seam.config import BinaryInfo
    from seam.desktop import DesktopSupervisor
    class Client:
        closed=False
        async def send_json(self,msg):
            self.msg=msg
    async def run():
        b=Broker(tmp_path)
        c=Client()
        s=None
        try:
            msg=dict(type="new",engine="codex",count=2,cwd=str(tmp_path),prompts="prompt-one\nprompt-two")
            with pytest.raises(ValueError):
                await b.dispatch(c,dict(msg,count=3))
            await b.dispatch(c,msg)
            x,y=b.tasks.values()
            assert y["firstPrompt"]=="prompt-two"
            fake=BinaryInfo("codex","fake","0","mock")
            s=DesktopSupervisor(cwd=tmp_path,seam_home=tmp_path,initial_engine="codex",binaries=(fake,)*3)
            sent=[]
            async def capture(i,**payload):
                sent.append(payload)
            await s.start(x,capture,None)
            assert sent[0]["args"][-1]=="prompt-one"
            assert s.manual==0 and s._part_auto_user_turns==1
            assert not x.get("firstPrompt")
        finally:
            if s:
                await s.close()
            await b.close()
    asyncio.run(run())


def test_changed_head_requires_review(tmp_path):
    from seam.studio import check_resume,identity,branch_at
    root=repo(tmp_path)
    saved=dict(sid="test",cwd=str(root),branch=branch_at(root),engine="codex",identity=identity(root),thread="x",part=1)
    row=dict(session_id="test",cwd=str(root),engine="codex",latest_thread_id="x",latest_part_index=1,
             latest_status="active",active_elsewhere=False)
    assert not check_resume(saved,row,branch_at(root))
    (root/"source.txt").write_text("different")
    projects.git(root,"commit","-qam","change")
    assert "提交已变化" in check_resume(saved,row,branch_at(root))

def test_clipboard_png_is_never_submitted(tmp_path):
    import base64
    async def run():
        b=Broker(tmp_path)
        tid=b.add(dict(cwd=str(tmp_path),engine="cmd"))
        ws=object()
        b.clients[ws]={tid}
        b.tasks[tid].update(state="idle")
        sent=[]
        async def capture(i,**payload):
            sent.append(payload)
        b.send=capture
        data=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        await b.dispatch(ws,dict(type="image",id=tid,data=base64.b64encode(data).decode()))
        text=sent[0]["text"]
        assert "\r" not in text and "\n" not in text and Path(text.strip('"')).read_bytes()==data
        await b.close()
    asyncio.run(run())
