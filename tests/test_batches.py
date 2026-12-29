"""Batch planning and scheduling with isolated Git repos, no paid calls."""
import asyncio
import os
from pathlib import Path

import pytest
from aiohttp import web

from seam import batches, projects
from seam.config import BinaryInfo
from seam.desktop import AI, Broker, DesktopSupervisor
from seam.isolation import SeamCredentials
from test_desktop_handoff import first_turn, record, until
from test_fleet import repo


class Client:
    closed = False

    async def send_json(self, msg):
        self.last = msg


def shell_request(root, **fields):
    return dict(type="new", cwd=str(root), engine="cmd" if os.name == "nt" else "shell", **fields)


def commit(cwd, filename, text):
    (Path(cwd) / filename).write_text(text)
    projects.git(cwd, "add", ".")
    projects.git(cwd, "commit", "-qm", text)


@pytest.mark.parametrize("conflict", [True, False])
def test_multiple_dependencies(tmp_path, monkeypatch, conflict):
    root = repo(tmp_path)
    monkeypatch.setattr("seam.desktop.memory", lambda: {})

    async def run():
        b = Broker(tmp_path)
        await b.start()
        try:
            client = Client()
            await b.dispatch(client, shell_request(root, mode="worktree", inherit=True, count=3,
                                                  jobs=[{}, {}, {"needs": [1, 2]}]))
            await b.queue.join()
            a, x, y = b.tasks.values()
            assert y["state"] == "queued"
            commit(a["cwd"], "api.txt", "api")
            commit(x["cwd"], "api.txt" if conflict else "page.txt", "page")
            await b.stop(a["id"], "completed")
            assert b.dependencies(y) == [x["id"]]
            await b.stop(x["id"], "completed")
            await until(lambda: y.get("inheritError") or y.get("pid"))
            if conflict:
                assert "冲突" in y["inheritError"] and not y.get("pid")
                assert not (tmp_path / "worktrees" / y["id"]).exists()
            else:
                for filename in ("api.txt", "page.txt"):
                    assert (Path(y["cwd"]) / filename).exists()
                assert projects.changes(y) == []
                commit(y["cwd"], "checks.txt", "ok")
                r = projects.integrate(tmp_path, [a, x, y], "echo ok", "batch", os.environ)
                assert r["passed"], r
            assert not projects.git(root, "status", "--porcelain")
            assert not (root / "api.txt").exists()
        finally:
            await b.close()

    asyncio.run(asyncio.wait_for(run(), 35))


def test_serial_dirty_parent_recheck(tmp_path, monkeypatch):
    root = repo(tmp_path)
    monkeypatch.setattr("seam.desktop.memory", lambda: {})

    async def run():
        b = Broker(tmp_path)
        await b.start()
        try:
            client = Client()
            await b.dispatch(client, shell_request(root, mode="isolated", count=2, serial=True, inherit=True))
            await b.queue.join()
            a, x = b.tasks.values()
            (Path(a["cwd"]) / "new").write_text("not committed")
            await b.stop(a["id"], "completed")
            await until(lambda: x.get("inheritError"))
            assert "未提交" in x["inheritError"] and x["state"] == "queued"
            commit(a["cwd"], "new", "ready")
            await b.dispatch(client, dict(type="recheck", id=x["id"]))
            await until(lambda: x.get("pid"))
            assert (Path(x["cwd"]) / "new").read_text() == "ready"
        finally:
            await b.close()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_caps_pause_and_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr("seam.desktop.memory", lambda: {})

    async def run():
        b = Broker(tmp_path)
        await b.start()
        try:
            c = Client()
            await b.dispatch(c, shell_request(tmp_path, count=16, parallelism=6, jobs=[{}] * 16))
            await b.queue.join()
            rows = list(b.tasks.values())
            # Queue completion precedes the asynchronous PTY started event on busy hosts.
            await until(lambda: all(t.get("pid") for t in rows[:6]))
            assert sum(bool(t.get("pid")) for t in rows) == 6
            group = rows[0]["plan"]["batch"]
            await b.dispatch(c, dict(type="batch", batch=group, action="pause"))
            rows[0].update(lifetimeInput=15, lifetimeOutput=35)
            await b.stop(rows[0]["id"], "completed")
            await asyncio.sleep(.55)
            assert not rows[6].get("pid")
            await b.dispatch(c, dict(type="batch", batch=group, action="resume"))
            await until(lambda: rows[6].get("pid"))
            assert not rows[7].get("pid")
            report = b.batch_report()[0]
            assert report["done"] == 1 and report["queued"] == 9 and report["tokens"] == 50
        finally:
            await b.close()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_structured_assignment_and_draft(tmp_path, monkeypatch):
    creds = SeamCredentials(api_key="test-fixture", claude_api_key="test-fixture", gemini_api_key="test-fixture")
    monkeypatch.setattr("seam.desktop.load_credentials", lambda *a, **k: creds)
    text = "first task\nsecond line of same task"

    async def run():
        b = Broker(tmp_path)
        c = Client()
        b.binaries = (BinaryInfo("codex", "fake", "0", "mock"),) * 3
        sup = DesktopSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="codex", binaries=b.binaries)
        sup.creds = creds
        sent = []

        async def capture(tid, **msg):
            sent.append(msg)

        try:
            msg = dict(type="new", engine="codex", cwd=str(tmp_path), count=3, finish=True,
                       jobs=[dict(prompt=text), dict(engine="claude", prompt="B"),
                             dict(prompt="C", engine="gemini", needs=[1, 3])])
            with pytest.raises(ValueError):
                await b.dispatch(c, msg)
            assert not b.tasks and not b.studio.queue
            msg["jobs"][2]["needs"] = [1, 2]
            await b.dispatch(c, msg)
            assert [t["engine"] for t in b.tasks.values()] == list(AI)
            a, x, y = b.tasks.values()
            assert b.dependencies(y) == [a["id"], x["id"]]
            assert b.studio.drafts()[0]["firstPrompt"] == text
            await b.dispatch(c, dict(type="notebook", data={"text": text}))
            await b.dispatch(c, dict(type="notebook", load=True))
            assert c.last["draft"]["text"] == text
            if os.name == "nt":
                assert "first task" not in b.studio.path.read_text("utf8")
            await sup.start(a, capture, None)
            assert sent[0]["args"][-1] == text and text in sup.lane_instructions
            a.update(state="idle")
            t = first_turn(sup, manual=False)
            t.api_calls = 2
            await sup._push_hud_state()
            assert a["state"] != "completed"
            record(sup, "assistant", "verified\n<seam_done/>")
            t.in_flight = 1
            await sup._push_hud_state()
            assert a["state"] != "completed"
            t.in_flight = 0
            await sup._push_hud_state()
            assert a["state"] == "completed" and b.dependencies(y) == [x["id"]]
        finally:
            await sup.close()
            await b.close()

    asyncio.run(run())


def test_smart_memory_and_legacy():
    assert batches.capacity({"parallelism": -1, "batch": "b"}, [], {"free": 1300, "available": 4096}, 0)
    assert not batches.capacity({"parallelism": -1, "batch": "b"}, [], {"free": 4096, "available": 6000}, 0)
    assert batches.assignments(dict(engine="codex", count=2, prompts="A\nB"), AI)[1][1] == "B"


@pytest.mark.parametrize("fmt,engine", [("responses", "codex"), ("messages", "claude"),
                                        ("gemini", "gemini"), ("chat", "codex")])
def test_suggestion_local_server(fmt, engine):
    async def run():
        result = "A\nstep\n \n\nB"
        seen = []

        async def handle(request):
            seen.append(await request.json())
            return web.json_response(dict(output=[dict(content=[dict(type="output_text", text=result)])],
                                          content=[dict(type="text", text=result)],
                                          candidates=[dict(content=dict(parts=[dict(text=result)]))],
                                          choices=[dict(message=dict(content=result))]))

        app = web.Application()
        app.router.add_post("/{path:.*}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            base = "http://127.0.0.1:" + str(runner.addresses[0][1])
            c = SeamCredentials(upstream_url=base, api_key="local-fixture", claude_upstream_url=base,
                                gemini_upstream_url=base, claude_api_key="local-fixture", gemini_api_key="local-fixture")
            setattr(c, engine + "_format", fmt)
            assert await batches.suggest(c, engine, "tasks") == "A\nstep\n\nB"
            assert len(seen) == 1
        finally:
            await runner.cleanup()

    asyncio.run(run())
