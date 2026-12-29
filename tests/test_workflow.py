"""Workflow regressions. Use disposable repositories, PTYs and model fixtures only."""
import asyncio
import os
from pathlib import Path

import pytest

from seam import projects, workflow
from seam.desktop import AI, Broker, DesktopSupervisor
from seam.config import BinaryInfo
from seam.isolation import SeamCredentials
from seam.vault import seal
from test_batches import Client, commit, shell_request
from test_desktop_handoff import first_turn, finish, record, until
from test_fleet import repo


def independent(home, root, tid, command="echo ok"):
    plan = dict(projects.project(root), strict=True, mode="worktree", laneCommand=seal(command), after=[],
                profile="", assigned=True, finish=True, workflow="修复缺陷", repairs=1)
    cwd = projects.prepare(home, tid, plan)
    commit(cwd, "source.txt", tid)
    return dict(cwd=cwd, plan=plan, id=tid, title=tid, engine="codex", state="idle", pid=123,
                goal="", label=tid, part=1, settings={}, firstPrompt="fix this")


def test_strict_stale_delivery(tmp_path):
    async def run():
        root = repo(tmp_path)
        b = Broker(tmp_path)
        try:
            a = b.tasks["a"] = independent(tmp_path, root, "a")
            child = dict(plan=dict(after=["a"]))
            b.start_check(a)
            assert b.dependencies(child) == ["a"] and not b.review_rows()
            await b.lane_checks["a"]
            assert not b.dependencies(child) and b.review_rows()["a"]["verifiedHead"]
            pinned = projects.inherit_commits(tmp_path, a["plan"], [a])["start"]
            assert pinned == a["verifiedHead"]
            commit(a["cwd"], "other.txt", "changed")
            with pytest.raises(ValueError, match="重新验收"):
                projects.inherit_commits(tmp_path, a["plan"], [a])
            with pytest.raises(ValueError, match="重新验收"):
                projects.integrate(tmp_path, [a], "", "wrong", os.environ)
            assert not (tmp_path / "integration").exists()
            b.start_check(a)
            await b.lane_checks["a"]
            assert a["verifiedHead"] != pinned
            restored = Broker(tmp_path)
            try:
                assert restored.review_rows()["a"]["verifiedHead"] == a["verifiedHead"]
                assert not restored.dependencies(child)
                await restored.dispatch(Client(), dict(type="trail", id="a"))
            finally:
                await restored.close()
            await b.stop("a", "completed")
            assert not b.dependencies(child)
            assert b.studio.results["a"]["verifiedHead"] == a["verifiedHead"]
            assert "退出码 0" in workflow.timeline(tmp_path, "a")
        finally:
            await b.close()
    asyncio.run(run())


@pytest.mark.parametrize("inherit", [True, False])
def test_scheduler_validates_closed_lane(tmp_path, monkeypatch, inherit):
    monkeypatch.setattr("seam.desktop.memory", lambda: {})
    async def run():
        root = repo(tmp_path)
        b = Broker(tmp_path)
        await b.start()
        try:
            c = Client()
            await b.dispatch(c, shell_request(root, mode="worktree", count=2, serial=True,
                                              inherit=inherit, laneCommand="echo checked"))
            await b.queue.join()
            a, child = b.tasks.values()
            await until(lambda: a.get("pid"))
            await b.dispatch(c, dict(type="stop", id=a["id"], completed=True))
            await b.lane_checks[a["id"]]
            assert not a.get("verifiedHead") and b.dependencies(child)
            commit(a["cwd"], "new.txt", "done")
            b.paused_batches.add(a["plan"]["batch"])
            b.start_check(a)
            await b.lane_checks[a["id"]]
            await b.stop(a["id"], "completed")
            commit(a["cwd"], "new.txt", "later")
            b.paused_batches.clear()
            await until(lambda: child.get("inheritError"))
            assert not child.get("pid") and "重新验收" in child["inheritError"]
        finally:
            await b.close()
    asyncio.run(run())


def test_auto_repair_no_replay(tmp_path, monkeypatch):
    monkeypatch.setattr("seam.desktop.memory", lambda: {})
    async def run():
        b = Broker(tmp_path)
        a = b.tasks["a"] = independent(tmp_path, repo(tmp_path), "a", 'python -c "exit(3)"')
        sup = b.supervisors["a"] = DesktopSupervisor(
            cwd=Path(a["cwd"]), seam_home=tmp_path, initial_engine="codex",
            binaries=(BinaryInfo("codex", "fake", "0", "mock"),) * 3)
        sup.creds = SeamCredentials(api_key="unit-test")
        sent = []

        async def capture(tid, **msg):
            sent.append(msg)
        try:
            await sup.start(a, capture, None)
            a.update(state="idle")
            t = first_turn(sup, manual=False)
            t.api_calls = 3
            record(sup, "assistant", "verified\n<seam_done/>")
            await sup._push_hud_state()
            assert a["state"] != "completed" and a["checkState"] == "requested"
            b.start_check(a, True)
            await b.lane_checks["a"]
            assert a["checkState"] == "repair", a
            assert sup.manual == 0 and a["repairsUsed"] == 1
            assert "退出码 3" in sent[-1]["text"]
            assert b.studio.sessions[a["sid"]]["repairsUsed"] == 1
            for _ in range(3):
                await sup._push_hud_state()
                assert a["checkState"] == "repair"
            finish(sup, t, sent[-1]["text"], "done again\n<seam_done/>")
            sup._sync_native_jsonl_metadata()
            await sup._push_hud_state()
            assert a["checkState"] == "requested"
            publisher = asyncio.create_task(b.publish())
            try:
                await until(lambda: a["checkState"] == "blocked")
            finally:
                publisher.cancel()
                await asyncio.gather(publisher, return_exceptions=True)
            assert "退出码 3" in a["checkNote"]
            assert len(sent) == 2 and not a.get("verifiedHead")
            assert "返工 1/1" in sup._save_part_handoff("limit", "idle_snapshot").snapshot
            assert "返工 1/1" in sup.store.load_handoff_for_part(1).to_markdown()
        finally:
            await b.close()
    asyncio.run(run())


def test_check_mutation_and_cancel(tmp_path, monkeypatch):
    async def run():
        b = Broker(tmp_path)
        try:
            a = b.tasks["a"] = independent(tmp_path, repo(tmp_path), "a")
            async def move(*args):
                commit(a["cwd"], "new.txt", "drift")
                return 0, "passed"
            monkeypatch.setattr(workflow, "run_check", move)
            b.start_check(a)
            await b.lane_checks["a"]
            assert "已变" in a["checkNote"] and not b.review_rows()
            monkeypatch.undo()
            a["plan"]["laneCommand"] = seal('python -c "import time; time.sleep(15)"')
            b.start_check(a)
            with pytest.raises(ValueError):
                b.start_check(a)
            job = b.lane_checks["a"]
            await asyncio.sleep(.6)
            await b.dispatch(Client(), dict(type="cancel_lane", id="a"))
            await asyncio.wait_for(asyncio.gather(job, return_exceptions=True), 3)
            assert not b.review_rows() and a["checkState"] == "blocked"
        finally:
            await b.close()
    asyncio.run(run())


def test_input_revokes_pass(tmp_path, monkeypatch):
    async def run():
        b, c = Broker(tmp_path), Client()
        sent = []

        async def capture(tid, **msg):
            sent.append(msg)

        monkeypatch.setattr(b, "send", capture)
        b.clients[c] = {"a"}
        try:
            a = b.tasks["a"] = independent(tmp_path, repo(tmp_path), "a")
            for msg in [dict(type="input", text="x"), dict(type="image", data="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")]:
                b.start_check(a)
                await b.lane_checks["a"]
                assert b.delivered(a) and "a" in b.studio.results
                await b.dispatch(c, dict(msg, id="a"))
                assert not b.delivered(a) and not a.get("verifiedHead")
                assert "a" not in b.studio.results and not b.review_rows()
            assert len(sent) == 2
        finally:
            await b.close()
    asyncio.run(run())


def test_candidate_review(tmp_path, monkeypatch):
    async def run():
        b = Broker(tmp_path)
        root = repo(tmp_path)
        c = Client()
        calls = []
        async def model(creds, engine, text):
            calls.append((engine, text))
            return "PASS\nmatches the brief"
        monkeypatch.setattr("seam.workflow.batches.request_text", model)
        monkeypatch.setattr("seam.desktop.load_credentials", lambda *a, **k: SeamCredentials())
        try:
            for tid in ("one", "two"):
                a = b.tasks[tid] = independent(tmp_path, root, tid)
                a["plan"].update(reviewer="claude", brief=seal("task"), race=True, batch="b")
                b.start_check(a)
                await b.lane_checks[tid]
                assert a["checkState"] == "passed", a
                await b.dispatch(c, dict(type="candidate", id=tid))
                assert "+" + tid in c.last["text"]
            assert len(calls) == 2 and calls[0][0] == "claude" and "+one" in calls[0][1]
            with pytest.raises(ValueError, match="同组"):
                await b.dispatch(c, dict(type="integrate", ids=["one","two"], command=""))
            a["plan"]["reviewLimit"] = 1
            b.start_check(a, automatic=True)
            await b.lane_checks[tid]
            assert "上限" in a["checkNote"] and len(calls) == 2 and not b.review_rows().get(tid)
            async def dubious(*args):
                return "PASS"
            monkeypatch.setattr("seam.workflow.batches.request_text", dubious)
            b.start_check(a)
            await b.lane_checks[tid]
            assert a["checkState"] == "blocked" and not a.get("verifiedHead")
        finally:
            await b.close()
    asyncio.run(run())


def test_workflows_and_experience(tmp_path):
    jobs = [("codex", "修复 crash", [])]
    opts = workflow.configure(dict(workflow="自动选择", rules="example rule"), jobs, "shared", AI)
    workflow.specialize(opts, jobs[0][1])
    assert opts["workflow"] == "修复缺陷" and "example rule" in workflow.instructions(opts)
    assert "rules" not in workflow.public_plan(opts)
    with pytest.raises(ValueError):
        workflow.configure(dict(strict=True, laneCommand="echo ok"), jobs, "shared", AI)
    with pytest.raises(ValueError):
        workflow.configure(dict(reviewer="claude"), jobs, "worktree", AI)
    with pytest.raises(ValueError):
        workflow.configure(dict(race=True, laneCommand="echo ok"), jobs, "worktree", AI)
    async def run():
        b, c = Broker(tmp_path), Client()
        try:
            await b.dispatch(c, dict(type="experience", cwd=str(tmp_path), rules="local note", action="save"))
            if os.name == "nt":
                assert "local note" not in b.studio.path.read_text("utf8")
            await b.dispatch(c, dict(type="experience", cwd=str(tmp_path), action="read"))
            assert c.last["rules"] == "local note"
            await b.dispatch(c, dict(type="experience", cwd=str(tmp_path.parent), action="read"))
            assert c.last["rules"] == ""
        finally:
            await b.close()
    asyncio.run(run())


def test_progress_is_advisory():
    row = dict(state="running", calls=2)
    workflow.progress(row, 0, "a")
    row["calls"] = 15
    workflow.progress(row, 610, "a")
    assert row["stalled"] and row["state"] == "running"
    workflow.progress(row, 630, "b")
    assert not row["stalled"]
