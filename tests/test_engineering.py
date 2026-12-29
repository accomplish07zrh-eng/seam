"""Use local fixture providers and disposable repositories only."""
import asyncio

import aiohttp
import pytest

from seam import budget
from seam.desktop import Broker
from seam.isolation import SeamCredentials
from seam.proxy import SeamLoopbackProxy
from tests.mock_pirten import MockPirtenServer


def test_shared_budget_recovery(tmp_path):
    async def run():
        b = Broker(tmp_path)
        limits = budget.limits(dict(calls=1, batch=2, amount=1, tokens=5000), dict(perInput=1000, perOutput=2000))
        with pytest.raises(ValueError):
            budget.limits(dict(amount=1), b.prefs)
        a, c = (dict(id=tid, plan=dict(budget=limits, batch="group")) for tid in ("a", "c"))
        m, n = (budget.Meter(b.studio, row) for row in (a, c))
        assert m.reserve() == "" and m.reserve()
        m.record(200, 400)
        m.extend("calls")
        assert m.blocked() == "amount"
        assert not n.reserve()
        restored = Broker(tmp_path)
        again = budget.Meter(restored.studio, a)
        assert again.blocked() == "batch"
        again.extend("batch")
        assert again.blocked() == "amount"
        again.extend("amount")
        assert not again.reserve()
        assert again.lane["tokens"] == 600
        with pytest.raises(ValueError):
            again.extend("amount")
        await b.close()
        await restored.close()
    asyncio.run(run())


def test_budget_blocks_http_and_ws_before_forward(tmp_path):
    async def run():
        b = Broker(tmp_path)
        server = MockPirtenServer(expected_key="test-budget")
        port = await server.start()
        proxy = SeamLoopbackProxy(SeamCredentials(upstream_url=f"http://127.0.0.1:{port}", api_key="test-budget"))
        meter = budget.Meter(b.studio, dict(id="a", plan=dict(budget=dict(calls=1))))
        proxy.reserve_request = meter.reserve
        proxy.record_tokens = meter.record
        url = f"http://127.0.0.1:{await proxy.start()}/v1/responses"
        try:
            async with aiohttp.ClientSession() as session:
                body = dict(model="mock", input="hello")
                async with session.post(url, json=body) as resp:
                    await resp.read()
                    assert resp.status == 200
                async with session.post(url, json=body) as resp:
                    assert resp.status == 402
                async with session.ws_connect(url) as ws:
                    await ws.send_json(dict(type="response.create", response=body))
                    msg = await ws.receive_json(timeout=5)
                    assert msg["error"]["code"] == "budget_exhausted"
                assert len(server.received_payloads) == 1
                assert meter.lane["tokens"] > 0
        finally:
            await proxy.stop()
            await server.stop()
            await b.close()
    asyncio.run(run())


def test_skill_package_and_drift(tmp_path):
    from seam import skills, workflow
    folder = tmp_path / "demo"
    (folder/"references").mkdir(parents=True)
    (folder/"SKILL.md").write_text("---\nname: Test skill\ndescription: offline\n---\nRead references/info.md")
    ref = folder/"references/info.md"
    ref.write_text("first")
    (folder/".env").write_text("ignore")
    s = skills.inspect(folder)
    assert s["files"] == 2 and s["name"] == "Test skill" and s["resources"] == ["references/info.md"]
    plan = dict(skills=skills.bind([s, s]))
    assert len(skills.unpack(plan)) == 1
    assert str(folder/"SKILL.md") in workflow.instructions(plan)
    assert "skills" not in workflow.public_plan(plan)
    ref.write_text("second")
    with pytest.raises(ValueError, match="变化"):
        skills.bind(skills.unpack(plan))


@pytest.mark.parametrize("scenario", ["pass", "issue", "missing_tool", "mutation", "cancel", "failed_reproduction"])
def test_native_review(tmp_path, monkeypatch, scenario):
    from seam import workflow
    from seam.config import BinaryInfo
    from seam.vault import seal
    from test_desktop_handoff import first_turn, record, until
    from test_fleet import repo
    from test_workflow import independent
    from pathlib import Path
    import json

    monkeypatch.setattr("seam.desktop.memory", lambda: {})
    monkeypatch.setattr("seam.desktop.load_credentials", lambda *a, **k: SeamCredentials(api_key="test-budget"))

    async def run():
        b = Broker(tmp_path)
        b.binaries = (BinaryInfo("codex", "fake", "0", "mock"),) * 3
        a = b.tasks["a"] = independent(tmp_path, repo(tmp_path), "a")
        repro = 'python -c "from pathlib import Path; assert Path(\'source.txt\').read_text() == \'a\'"'
        if scenario == "failed_reproduction":
            repro = 'python -c "exit(7)"'
        a["plan"].update(nativeReview=True, reviewCalls=2, reviewer="codex", brief=seal("check file"),
                         reproduce=seal(repro), budget=dict(calls=4))
        a["_meter"] = budget.Meter(b.studio, a)
        seen = []

        async def capture(tid, **msg):
            if msg["type"] != "spawn_pty":
                return
            sup = b.supervisors[tid]
            seen.append(tid)
            assert sup.meter == a["_meter"] and "check file" in sup.pinned_goal
            assert sup.cwd != Path(a["cwd"])
            assert not sup.proxy.reserve_request() and not sup.proxy.reserve_request()
            if scenario == "cancel":
                return
            t = first_turn(sup, manual=False, count=0)
            t.api_calls = 2
            if scenario != "missing_tool":
                with sup._bound_jsonl_path.open("a", encoding="utf8") as f:
                    f.write(json.dumps(dict(type="response_item", payload=dict(type="function_call",
                            name="shell", arguments="git diff"))) + "\n")
            if scenario == "mutation":
                (Path(sup.cwd)/"source.txt").write_text("bad")
            record(sup, "assistant", ("ISSUES" if scenario == "issue" else "PASS") + "\nfile checked")
            b.tasks[tid].update(state="idle")

        b.send = capture
        try:
            b.start_check(a)
            job = b.lane_checks["a"]
            if scenario == "cancel":
                await until(lambda: seen or job.done())
                assert seen, a
                b.invalidate(a, "cancel")
                await asyncio.gather(job, return_exceptions=True)
            else:
                await asyncio.wait_for(job, 20)
            assert b.delivered(a) == (scenario == "pass"), a.get("checkNote")
            assert not a.get("reviewId") and set(b.tasks) == {"a"} and not b.supervisors
            assert (Path(a["cwd"])/"source.txt").read_text() == "a"
            assert "复测退出码" in workflow.timeline(tmp_path, "a")
            if scenario == "failed_reproduction":
                assert not seen and "复测退出码 7" in workflow.timeline(tmp_path, "a")
            else:
                assert seen and a["_meter"].lane["calls"] == 2
        finally:
            await b.close()
    asyncio.run(run())


def test_measure_rank_recover_and_forget(tmp_path):
    from seam import outcomes, workflow
    from test_batches import Client, commit
    from test_fleet import repo
    from test_workflow import independent

    async def run():
        b = Broker(tmp_path)
        c = Client()
        root = repo(tmp_path)
        try:
            for tid, score in [("first", 10), ("second", 17)]:
                task = b.tasks[tid] = independent(tmp_path, root, tid, f"echo SEAM_SCORE={score}")
                task["plan"].update(learn=True, ranking="score", batch="g", total=2, race=True)
                b.start_check(task)
                await b.lane_checks[tid]
                assert b.delivered(task), task.get("checkNote")
                await b.dispatch(c, dict(type="acceptance"))
                if tid == "first":
                    assert not c.last["rows"][0].get("winner")
                # Replacing the fixture line removes one line and adds one.
                assert outcomes.metric({**task["plan"], "ranking": "small"}, task["verifiedHead"], "") == 2
                await b.stop(tid, "completed")
            restored = Broker(tmp_path)
            try:
                await restored.dispatch(c, dict(type="acceptance"))
                assert [r["id"] for r in c.last["rows"] if r.get("winner")] == ["second"]
                plans = restored.studio.results
                a = plans["first"]
                key = outcomes.directory(a["plan"])
                assert len(outcomes.lessons(restored.studio, key)) == 2
                assert outcomes.recall(restored.studio, key + "-other") == ""
                await restored.dispatch(c, dict(type="experience", action="lessons", cwd=str(root)))
                assert a["verifiedHead"][:10] in c.last["text"]
                await restored.dispatch(c, dict(type="experience", action="clearLessons", cwd=str(root)))
                assert not outcomes.recall(restored.studio, key)
                assert outcomes.metric(a["plan"], "", "SEAM_SCORE=1\nSEAM_SCORE=2") is None
                assert "historyNotes" not in workflow.public_plan({"historyNotes":"private"})
                a["metric"] = 17
                await restored.dispatch(c, dict(type="acceptance"))
                assert not any(r.get("winner") for r in c.last["rows"])
                a["metric"] = 10
                commit(a["cwd"], "extra", "stale")
                await restored.dispatch(c, dict(type="acceptance"))
                assert not any(r.get("winner") for r in c.last["rows"])
                with pytest.raises(ValueError, match="提交已变化"):
                    await restored.dispatch(c, dict(type="integrate", ids=["second"], command="", heads={}))
            finally:
                await restored.close()
        finally:
            await b.close()
    asyncio.run(run())


def test_native_review_live_pty(tmp_path, monkeypatch):
    """Real PTY, Git command, JSONL and proxy with a local process standing in for Codex."""
    import os
    import shutil
    import sys
    from seam import desktop
    from seam.config import BinaryInfo
    from seam.vault import seal
    from test_fleet import repo
    from test_workflow import independent

    if not shutil.which("node") or not (desktop.HOST.parent/"node_modules/@xterm/addon-serialize").exists():
        pytest.skip("needs PTY host")

    script = tmp_path/"review_client.py"
    script.write_text("""
import json,sys,uuid,subprocess,os,urllib.request
from pathlib import Path
uid=str(uuid.uuid4())
url, folder=sys.argv[1:]
log=Path(folder)/"sessions"/("rollout-"+uid+".jsonl")
log.parent.mkdir(exist_ok=True,parents=True)
head=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()
assert Path("source.txt").read_text()=="review"
rows=[
 dict(type="session_meta",payload=dict(id=uid,cwd=os.getcwd())),
 dict(type="response_item",payload=dict(role="user",type="message",content="review")),
 dict(type="response_item",payload=dict(type="function_call",name="shell",arguments="git rev-parse HEAD")),
 dict(type="response_item",payload=dict(role="assistant",type="message",content="PASS\\nChecked "+head))]
log.write_text("\\n".join(map(json.dumps,rows)))
req=urllib.request.Request(url,data=json.dumps(dict(input="review",model="mock",prompt_cache_key=uid)).encode(),
 headers={"Content-Type":"application/json","session_id":uid})
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5) as response:
 response.read()
input()
""", encoding="utf8")

    async def run():
        b = Broker(tmp_path)
        server = MockPirtenServer(expected_key="fixture-key")
        port = await server.start()
        creds = SeamCredentials(api_key="fixture-key", upstream_url=f"http://127.0.0.1:{port}")
        monkeypatch.setattr(desktop, "load_credentials", lambda *a, **k: creds)
        monkeypatch.setattr(desktop, "memory", lambda: {})
        def spawn(self, *args, **kw):
            return dict(engine_home=str(tmp_path), cwd=str(kw["cwd"]), program=sys.executable,
                        args=["-u",str(script),f"http://127.0.0.1:{self.proxy.port}/v1/responses",str(tmp_path)],
                        env=dict(os.environ))
        monkeypatch.setattr(desktop.DesktopSupervisor, "_build_native_spawn_spec", spawn)
        b.binaries = (BinaryInfo("codex", "fake", "0", "mock"),) * 3
        try:
            await b.start()
            task = b.tasks["review"] = independent(tmp_path, repo(tmp_path), "review")
            task["engine"] = "claude"
            task["plan"].update(nativeReview=True, reviewCalls=3, reviewer="codex", brief=seal("review this"))
            b.start_check(task)
            await asyncio.wait_for(b.lane_checks["review"], 30)
            assert b.delivered(task), task.get("checkNote")
            assert task["reviewRequests"] == 1 and len(server.received_payloads) == 1
            assert len(b.tasks) == 1 and not b.owners
        finally:
            await b.close()
            await server.stop()
    asyncio.run(run())
