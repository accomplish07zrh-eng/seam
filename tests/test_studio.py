"""Recovery and live failure tests use temp folders and local mock terminals only."""
import asyncio
import os
import shutil
import subprocess
import sys
import time

import aiohttp
import pytest

from seam import desktop
from seam.config import BinaryInfo
from seam.desktop import Broker, DesktopSupervisor
from seam.store import SessionStore
from seam.studio import Studio, branch_at, check_resume, launch_delay, process_memory


def entry(home, cwd, i=1):
    st = SessionStore(cwd=cwd, seam_home=home, engine="codex")
    st.record_part(dict(status="active", part_index=3, thread_id=f"native-{i}", api_calls=42, user_turns=2))
    st.update_metadata(title=f"test-{i}", goal_enabled=True, pinned_goal="resume me")
    st.release_ownership()
    return dict(id=f"lane-{i}", engine="codex", sid=st.session_id, cwd=str(cwd), branch=branch_at(cwd))


class Client:
    closed = False
    async def send_json(self, row):
        self.row = row


def test_exact_recovery_and_archive(tmp_path):
    async def run():
        studio = Studio(tmp_path)
        lanes = [entry(tmp_path, tmp_path, i) for i in range(16)]
        for i, task in enumerate(lanes):
            studio.track(task, 3, f"native-{i}")
        for i, status in enumerate(["discarded","completed","closed"]):
            studio.mark(lanes[i]["sid"], status)
        studio.track(lanes[3], 3, "wrong")
        studio.track(lanes[4], 4, "native-4")
        studio.update_layout(dict(pin="lane-6", order=["lane-7","lane-6"], groups={"lane-6":"QA"},
                                  primary="lane-7", secondary="lane-6", terminal=True, sidebar=False,
                                  transcript="do not persist", key="not persisted"), {})
        assert "persist" not in studio.path.read_text()
        studio.handoffs(True)
        broker = Broker(tmp_path)
        assert broker.studio.handoffs() == 1
        c = Client()
        await broker.recovery(c)
        assert len(c.row["rows"]) == 13
        assert sum(not row["reason"] for row in c.row["rows"]) == 11
        assert c.row["layout"]["pin"] == "lane-6" and c.row["layout"]["secondary"] == "lane-6"
        msg = dict(type="restore", sids=[l["sid"] for l in lanes]*2)
        await broker.dispatch(c, msg)
        assert set(c.row["started"]) == {f"lane-{i}" for i in range(5,16)}
        await broker.dispatch(c, msg)
        assert not c.row["started"] and len(broker.tasks) == 11
        await broker.close()
        assert len([s for s in Studio(tmp_path).sessions.values() if s["status"]=="pending"]) == 13
    asyncio.run(run())


def test_branch_and_owner_at_launch(tmp_path, monkeypatch):
    async def run():
        subprocess.run(["git","init","-q","-b","first",str(tmp_path)], check=True)
        task = entry(tmp_path, tmp_path)
        broker = Broker(tmp_path)
        broker.studio.track(task, 3, "native-1")
        saved = broker.studio.sessions[task["sid"]]
        row = broker.history()[task["sid"]]
        assert check_resume(saved, dict(row,active_elsewhere=True), "first")
        assert check_resume(saved, dict(row,latest_thread_id="pending_p3"), "first")
        assert check_resume(saved, dict(row,cwd=str(tmp_path.parent)), "first")
        assert check_resume(saved, dict(row,engine="gemini"), "first")
        assert check_resume(saved, row, None)
        assert not check_resume(saved, row, "first")
        client = Client()
        await broker.recovery(client, {task["sid"]})
        assert client.row["started"] == [task["id"]]
        subprocess.run(["git","-C",str(tmp_path),"symbolic-ref","HEAD","refs/heads/other"], check=True)
        broker.binaries = (None,)*3
        worker = asyncio.create_task(broker.worker())
        try:
            await asyncio.wait_for(broker.queue.join(), 5)
            assert "分支" in broker.tasks[task["id"]]["notice"]
            assert not broker.supervisors
        finally:
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
            await broker.close()
    monkeypatch.setattr(desktop, "memory", lambda:{})
    asyncio.run(run())


def test_pressure_recovers_in_order_and_cancel(tmp_path, monkeypatch):
    assert launch_delay(dict(free=900, available=5000)) > launch_delay(dict(free=1500,available=3000)) > launch_delay({})
    assert process_memory([os.getpid()])[os.getpid()] > 0
    low = dict(free=300, available=2000)
    monkeypatch.setattr(desktop,"memory",lambda: low)
    monkeypatch.setattr(desktop,"shell_spec",lambda *_:{})
    async def run():
        broker = Broker(tmp_path)
        sent = []
        async def record(tid, **msg):
            sent.append(tid)
        broker.send = record
        ids = [broker.add(dict(engine="cmd", cwd=str(tmp_path))) for _ in range(3)]
        worker = asyncio.create_task(broker.worker())
        try:
            await asyncio.sleep(.1)
            assert not sent and "内存" in broker.tasks[ids[0]]["notice"]
            await broker.stop(ids[1])
            low.clear()
            await asyncio.wait_for(broker.queue.join(), 4)
            assert sent == ids[::2]
        finally:
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
            await broker.close()
    asyncio.run(run())


def test_alerts_never_resubmit(tmp_path):
    async def run():
        broker = Broker(tmp_path)
        fake = BinaryInfo("codex", "fake","0","mock")
        sup = DesktopSupervisor(cwd=tmp_path,seam_home=tmp_path,initial_engine="codex",binaries=(fake,)*3)
        task = broker.tasks[broker.add(dict(engine="codex",cwd=str(tmp_path),title="alert"))]
        sent = []
        async def capture(tid, **msg):
            sent.append(msg)
        try:
            await sup.start(task,capture,None)
            from seam.isolation import SeamCredentials
            sup.creds=SeamCredentials(api_key="sk-fake")
            task.update(state="idle")
            t=sup.proxy.telemetry
            t.api_calls=sup.thresholds.soft_calls-5
            await sup._push_hud_state()
            assert "尚未匹配本路会话记录" in task["notice"] and task["attention"]
            assert not task["turnProgress"]["logged"]
            from seam.handoff import NativeJsonlSummary
            sup._last_jsonl_summary=NativeJsonlSummary("native",0,"","","",False,[],[],[])
            await sup._push_hud_state()
            assert task["turnProgress"]["logged"] and "还需 2" in task["notice"] and task["attention"]
            t.api_calls=sup.thresholds.soft_calls+1
            sup.manual=1
            sup._last_jsonl_summary=NativeJsonlSummary("native",1,"start","start","",False,[],[],[])
            await sup._push_hud_state()
            assert task["state"]=="waiting" and "还需 1" in task["notice"]
            t.last_status_code=401
            await sup._push_hud_state()
            assert task["state"]=="error" and "401" in task["notice"]
            sup._cooldown_resume_at=time.time()+60
            sup._second_turn_sent=True
            await sup._push_hud_state()
            assert task["state"]=="cooldown"
            sup._cooldown_resume_at=0
            sup._second_turn_sent=False
            t.last_status_code=200
            t.in_flight=1
            t.last_activity_ts=time.time()-205
            await sup._push_hud_state()
            assert "没有响应" in task["notice"]
            assert len(sent)==1 and t.in_flight==1
            sup._second_turn_sent=True
            sup._second_turn_baseline_calls=sup.thresholds.soft_calls+1
            await sup._rollover_native_part(reason="timeout",is_auto=True)
            assert sup.part_index==1 and sup._second_turn_sent
            t.in_flight=0
            await sup._rollover_native_part(reason="timeout",is_auto=True)
            assert len(sent)==1 and not sup._second_turn_sent
            assert task["state"]=="waiting" and sup.handoff_blocked
            assert not sup._auto_ready() and not sup.auto_used
        finally:
            await sup.close()
    asyncio.run(run())


def test_failed_swap_retry_is_single_use(tmp_path, monkeypatch):
    memory = {"free": 4096, "available": 512}
    monkeypatch.setattr(desktop, "memory", lambda: memory)
    async def run():
        broker = Broker(tmp_path)
        fake = BinaryInfo("codex", "fake","0","mock")
        sup = DesktopSupervisor(cwd=tmp_path,seam_home=tmp_path,initial_engine="codex",binaries=(fake,)*3)
        tid = broker.add(dict(engine="codex",cwd=str(tmp_path),title="swap"))
        broker.supervisors[tid] = sup
        task = broker.tasks[tid]
        task["branch"] = branch_at(tmp_path)
        sent = []
        async def capture(tid, **msg):
            sent.append(msg)
        try:
            await sup.start(task,capture,None)
            await sup._rollover_native_part(reason="manual",is_auto=False)
            task.update(retrySwap=True,state="failed")
            msg = dict(type="retry_swap",id=tid)
            sup.proxy.telemetry.in_flight = 1
            with pytest.raises(ValueError):
                await broker.dispatch(None,msg)
            sup.proxy.telemetry.in_flight = 0
            with pytest.raises(ValueError, match="内存"):
                await broker.dispatch(None,msg)
            assert task["retrySwap"] and len(sent) == 2
            memory["available"] = 4096
            await asyncio.gather(broker.dispatch(None,msg),broker.dispatch(None,msg))
            assert len(sent)==3 and sent[-1]["part_index"]==sent[-2]["part_index"]==2
            assert sup.part_index==2 and task["state"]=="starting" and not task["retrySwap"]
        finally:
            await broker.close()
    asyncio.run(run())


@pytest.mark.skipif(not shutil.which("node") or not (desktop.HOST.parent/"node_modules/@xterm/addon-serialize").exists(), reason="needs PTY host")
def test_host_loss_and_explicit_resume(tmp_path,monkeypatch):
    # Start the real service, crash just its own test Node child, reconnect to the same private endpoint.
    instances=[]
    original=Broker.start
    fake = BinaryInfo("codex", "fake","0","mock")
    async def start(broker):
        broker.binaries=(fake,)*3
        await original(broker)
        instances.append(broker)
    monkeypatch.setattr(Broker,"start",start)
    monkeypatch.setattr(desktop,"memory",lambda:{})
    resumed=[]
    def spawn(self,*args,**kwargs):
        resumed.append(kwargs["resume_native_id"])
        proxies.append(self.proxy)
        return dict(engine_home=str(tmp_path),cwd=str(tmp_path),program=sys.executable,env=dict(os.environ),
                    args=["-u","-c","print('Do you want to proceed? Yes / No, Esc to cancel');input()"])
    proxies=[]
    monkeypatch.setattr(DesktopSupervisor,"_build_native_spawn_spec",spawn)
    async def run():
        task=entry(tmp_path,tmp_path)
        s=Studio(tmp_path)
        s.track(task,3,"native-1")
        service=asyncio.create_task(desktop.serve(tmp_path))
        async def until(ws, pred):
            while True:
                data=await ws.receive_json(timeout=7)
                assert data["type"]!="error", data
                if pred(data):
                    return data
        try:
            for i in range(100):
                if (tmp_path/"desktop.json").exists():break
                await asyncio.sleep(.05)
            info=desktop.endpoint(tmp_path)
            url=f"http://127.0.0.1:{info['port']}/desktop"
            async with aiohttp.ClientSession() as c:
                for turn in range(2):
                    async with c.ws_connect(url) as ws:
                        await ws.send_json(dict(key=info["key"]))
                        cand=await until(ws,lambda x:x["type"]=="recovery")
                        assert cand["rows"][0]["sid"]==task["sid"] and not cand["rows"][0]["reason"]
                        assert not instances[-1].tasks
                        await ws.send_json(dict(type="restore",sids=[task["sid"]]))
                        ready=await until(ws,lambda x:x["type"]=="tasks" and x["tasks"] and x["tasks"][0].get("permission"))
                        assert ready["tasks"][0]["goal"]=="resume me"
                        assert ready["tasks"][0]["calls"]==42
                        if turn==0:
                            instances[0].node.kill()
                            for i in range(140):
                                if len(instances)>1:break
                                await asyncio.sleep(.05)
                            assert len(instances)==2
                assert resumed==["native-1","native-1"]
        finally:
            service.cancel()
            result = (await asyncio.gather(service,return_exceptions=True))[0]
            assert isinstance(result,asyncio.CancelledError), result
            assert all(not p._client or p._client.closed for p in proxies)
    asyncio.run(asyncio.wait_for(run(),25))
