"""One real broker, real terminal, independent desktop, CLI, MCP and ACP clients."""

import asyncio
import json
import os
import shutil
import sys

import aiohttp
import pytest

from seam import desktop, shared
from seam.control import Activity
from test_desktop import until
from test_desktop_handoff import lane


def test_activity_log_and_wait(tmp_path):
    async def run():
        a = Activity(tmp_path)
        a.emit("cli", "A", "note", "one", {"id": "1"})
        cursor = a.cursor
        waiter = asyncio.create_task(a.read(cursor, "2", 1))
        await asyncio.sleep(0.02)
        a.emit("desktop", "桌面", "input", "two", {"id": "1"})
        await asyncio.sleep(0.02)
        assert not waiter.done()
        a.emit("mcp", "B", "submit", "three", {"id": "2"})
        res = await waiter
        assert len(res["events"]) == 1 and res["events"][0]["actor"] == "B"
        assert (await a.read(a.cursor, wait=0.03))["events"] == []
        a.flush()
        again = Activity(tmp_path)
        assert again.cursor == a.cursor
        first = await again.read(limit=1)
        assert first["more"] and first["cursor"] == cursor
        assert len((await again.read(first["cursor"]))["events"]) == 2
        assert (await again.read(a.cursor + 1))["gap"]

    asyncio.run(run())


def test_agent_submit_keeps_human_count_and_settings(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            b = desktop.Broker(tmp_path)
            t = sup.task
            tid = t["id"]
            t.update(pid=100, state="idle")
            b.tasks[tid] = t
            b.supervisors[tid] = sup

            async def accept(tid, **msg):
                sent.append(msg)
                b.control.receipts[msg["token"]].set_result(True)

            sup.send = accept

            async def op(kind, **fields):
                return await b.control.execute(
                    "mcp", "MCP · worker", dict(type=kind, id=tid, **fields)
                )

            try:
                await op(
                    "configure",
                    settings={"limit": 8, "goalEnabled": True, "goal": "sample"},
                    revision=0,
                )
                assert sup.max_auto_rollovers == 8
                with pytest.raises(ValueError, match="更新"):
                    await op("configure", settings={"limit": 9}, revision=0)
                with pytest.raises(ValueError, match="换段"):
                    await op("submit", text="stale", part=2)
                t["permission"] = True
                with pytest.raises(ValueError):
                    await op("submit", text="approve")
                t["permission"] = False
                await op("submit", text="line1\nline2", revision=1)
                assert (
                    sent[-1]["type"] == "submit_pty_prompt"
                    and sent[-1]["text"] == "line1\nline2"
                )
                assert not sup.entered and sup.manual == 0 and t["agentTurns"] == 1
                with pytest.raises(ValueError, match="输入"):
                    await op("submit", text="duplicate")
                assert "line1" not in str(b.control.activity.rows)
                assert (await op("get"))["lastActor"] == "MCP · worker"
            finally:
                b.tasks.clear()
                b.supervisors.clear()
                await b.close()

    asyncio.run(run())


async def rpc(home, adapter, method, params):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "seam.cli",
        "--seam-home",
        str(home),
        adapter,
        "--desktop",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        request = dict(jsonrpc="2.0", id=1, method=method, params=params)
        stdout, err = await asyncio.wait_for(
            proc.communicate(json.dumps(request).encode() + b"\n"), 20
        )
        assert proc.returncode == 0, err
        return json.loads(stdout)["result"]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.skipif(
    not shutil.which("node")
    or not (desktop.HOST.parent / "node_modules/@xterm/headless").exists(),
    reason="needs PTY host",
)
def test_shared_terminal_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "memory", lambda: {})

    async def run():
        service = asyncio.create_task(desktop.serve(tmp_path))
        try:
            for _ in range(150):
                if (tmp_path / "desktop.json").exists():
                    break
                await asyncio.sleep(0.05)
            info = desktop.endpoint(tmp_path)
            base = f"http://127.0.0.1:{info['port']}"

            async def call(op, **fields):
                return await shared.call(tmp_path, "cli", "test", op, fields)

            async with aiohttp.ClientSession() as client:
                async with client.post(base + "/control", json={"type": "list"}) as bad:
                    assert bad.status == 403
                async with client.post(
                    base + "/control",
                    headers={
                        "Authorization": "Bearer " + info["key"],
                        "Origin": "null",
                    },
                ) as bad:
                    assert bad.status == 403
                async with client.ws_connect(base + "/desktop") as ws:
                    await ws.send_json({"key": info["key"]})
                    assert (await until(ws, lambda m: m["type"] == "defaults"))[
                        "sharedControl"
                    ]
                    tools = (await rpc(tmp_path, "mcp", "tools/list", {}))["tools"]
                    assert tools and all(
                        t["name"].startswith("seam_desktop_") for t in tools
                    )
                    opts = dict(
                        cwd=str(tmp_path),
                        engine="cmd" if os.name == "nt" else "shell",
                        count=2,
                        actor="Build",
                        requestId="once",
                    )
                    result = await rpc(
                        tmp_path,
                        "mcp",
                        "tools/call",
                        dict(name="seam_desktop_new", arguments=opts),
                    )
                    assert not result["isError"], result
                    created = json.loads(result["content"][0]["text"])
                    ids = created["ids"]
                    assert len(ids) == 2 and created["batchId"]
                    tasks = (
                        await until(
                            ws,
                            lambda m: (
                                m["type"] == "tasks"
                                and len(m["tasks"]) == 2
                                and all(t.get("pid") for t in m["tasks"])
                            ),
                        )
                    )["tasks"]
                    assert all(t["creator"] == "MCP · Build" for t in tasks)
                    assert (await shared.call(tmp_path, "mcp", "Build", "new", opts))[
                        "ids"
                    ] == ids
                    with pytest.raises(ValueError, match="requestId"):
                        await shared.call(
                            tmp_path, "mcp", "Build", "new", dict(opts, count=1)
                        )
                    tid = ids[0]
                    cursor = (await call("list"))["cursor"]
                    await ws.send_json(dict(type="view", ids=[tid]))
                    await until(ws, lambda m: m["type"] == "snapshot")
                    await ws.send_json(
                        dict(
                            type="input",
                            id=tid,
                            text="echo desktop_marker",
                            receipt="draft",
                        )
                    )
                    await until(ws, lambda m: m.get("receipt") == "draft")
                    with pytest.raises(ValueError, match="输入"):
                        await call("submit", id=tid, text="echo must_not_mix")
                    await ws.send_json(
                        dict(type="input", id=tid, text="\r", receipt="entered")
                    )
                    await until(ws, lambda m: m.get("receipt") == "entered")
                    events = await call("events", id=tid, after=cursor)
                    assert any(
                        r["source"] == "desktop" and r["op"] == "input"
                        for r in events["events"]
                    )
                    rev = (await call("get", id=tid))["revision"]
                    args = dict(
                        type="submit", id=tid, text="echo shared_marker", revision=rev
                    )
                    result = await rpc(
                        tmp_path,
                        "acp",
                        "_seam/control",
                        dict(actor="QA", operation="submit", params=args),
                    )
                    assert result["ok"]
                    with pytest.raises(ValueError, match="更新"):
                        await call("submit", id=tid, revision=rev, text="echo stale")
                    await ws.send_json(dict(type="activity"))
                    feed = await until(ws, lambda m: m["type"] == "activity")
                    assert any(
                        r["actor"] == "ACP · QA" and r["id"] == tid
                        for r in feed["rows"]
                    )
                    assert "desktop_marker" not in str(feed)
                # Neither the desktop nor either stdio process is needed to keep the PTY alive.
                for _ in range(30):
                    text = (await call("screen", id=tid))["text"]
                    if "shared_marker" in text:
                        break
                    await asyncio.sleep(0.1)
                assert (
                    "desktop_marker" in text
                    and "shared_marker" in text
                    and "must_not_mix" not in text
                )
                assert len((await call("list", batch=created["batchId"]))["tasks"]) == 2
                watch = await call("watch", batch=created["batchId"])
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "seam.cli",
                    "--seam-home",
                    str(tmp_path),
                    "control",
                    "wait",
                    "--watch",
                    watch["watch"],
                    "--timeout",
                    "15",
                    stdout=asyncio.subprocess.PIPE,
                )
                try:
                    await asyncio.sleep(1.2)
                    assert proc.returncode is None
                    await call("stop", id=tid, completed=True)
                    await asyncio.sleep(0.55)
                    assert proc.returncode is None
                    assert (await call("inbox"))["watches"][0]["done"] == 1
                    async with client.ws_connect(base + "/desktop") as viewer:
                        await viewer.send_json({"key": info["key"]})
                        await until(viewer, lambda m: m["type"] == "defaults")
                        await viewer.send_json(dict(type="activity"))
                        activity = await until(
                            viewer, lambda m: m["type"] == "activity"
                        )
                        assert activity["titles"][tid] == tasks[0]["title"]
                    await call("stop", id=ids[1], completed=True)
                    stdout, _ = await asyncio.wait_for(proc.communicate(), 12)
                    assert proc.returncode == 0 and len(stdout.splitlines()) == 1
                    assert json.loads(stdout)["state"] == "completed"
                    assert (await call("inbox"))["watches"][0]["done"] == 2
                    await call("unwatch", watch=watch["watch"])
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                assert (await call("list"))["tasks"] == []
        finally:
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)

    asyncio.run(run())


def test_one_shot_batch_and_restart(tmp_path, monkeypatch):
    async def run():
        b = desktop.Broker(tmp_path)
        watches = b.control.watches

        def row(i):
            return dict(id=i, state="running", plan={"batch": "b", "total": 2})

        b.tasks.update(a=row("a"), b=row("b"))
        try:
            entry = watches.create("test", batch="b")
            key = entry["watch"]
            assert watches.create("test", batch="b")["watch"] == key
            waiter = asyncio.create_task(watches.wait(key, 5))
            await asyncio.sleep(0.01)
            b.tasks["a"]["state"] = "completed"
            t = b.tasks["b"]
            for state in ("rolling", "cooldown", "checking", "queued", "idle"):
                t.update(state=state)
                watches.tick()
                assert entry["state"] == "waiting"
            t.update(state="waiting", checkState="repair")
            watches.tick()
            assert entry["state"] == "waiting"
            t.update(state="failed", retry=True)
            b.prefs["night"] = True
            watches.tick()
            assert entry["state"] == "waiting"
            t.update(state="idle", permission=True)
            watches.tick()
            assert entry["state"] == "waiting"
            t.update(state="completed", permission=False)
            b.studio.plans["a"] = {"ids": ["a", "b"]}
            watches.tick()
            assert entry["state"] == "waiting"
            b.studio.plans.clear()
            b.review_ids = ["a", "b"]
            b.verifying = True
            watches.tick()
            assert entry["state"] == "waiting"
            b.verifying = False
            b.integration = dict(ids=["a", "b"], passed=False)
            watches.tick()
            result = await waiter
            assert (
                result["state"] == "attention"
                and result["issues"][0]["reason"] == "integration_failed"
            )
            watches.tick()
            assert len([r for r in b.control.activity.rows if r["op"] == "wake"]) == 1
            restored = desktop.Broker(tmp_path)
            try:
                assert (await restored.control.watches.wait(key, 0)) == result
            finally:
                await restored.close()
            b.integration["passed"] = True
            assert watches.create("test", batch="b")["state"] == "completed"
            t.update(state="waiting", permission=True)
            pending = watches.create("another", tid="b")
            for m in watches.since:
                watches.since[m] -= 10
            watches.tick()
            assert pending["issues"][0]["reason"] == "permission"
            t.update(permission=False, state="running")
            row2 = watches.create("test", tid="b")
            waiting = asyncio.create_task(watches.wait(row2["watch"], 5))
            await asyncio.sleep(0.01)
            watches.remove(row2["watch"])
            assert (await waiting)["state"] == "removed" and t["state"] == "running"
        finally:
            await b.close()

    asyncio.run(run())


def test_quiet_wait_reconnect_and_timeout(tmp_path, monkeypatch, capsys):
    async def run():
        ops = []

        async def call(home, source, actor, op, data):
            ops.append(op)
            if op == "watch":
                return {"watch": "saved"}
            assert data["watch"] == "saved"
            if len(ops) == 2:
                raise aiohttp.ServerDisconnectedError()
            if len(ops) == 3:
                return {"watch": "saved", "state": "waiting"}
            return {"watch": "saved", "state": "completed"}

        monkeypatch.setattr(shared, "call", call)
        result = await shared.wait_cli(tmp_path, "test", dict(id="lane"))
        assert result["state"] == "completed" and ops == [
            "watch",
            "wait",
            "wait",
            "wait",
        ]
        assert capsys.readouterr() == ("", "")

        async def pending(*args):
            return {"watch": "saved", "state": "waiting"}

        monkeypatch.setattr(shared, "call", pending)
        with pytest.raises(ValueError):
            await shared.wait_cli(tmp_path, "test", dict(watch="saved", timeout=-1))
        from types import SimpleNamespace

        ticks = iter([1, 1, 3])
        monkeypatch.setattr(
            shared, "time", SimpleNamespace(monotonic=lambda: next(ticks))
        )
        assert (
            await shared.wait_cli(tmp_path, "test", dict(watch="saved", timeout=1))
        )["state"] == "waiting"

    asyncio.run(run())


def test_transient_error_and_interrupted_review(tmp_path):
    async def run():
        b = desktop.Broker(tmp_path)
        try:
            watches = b.control.watches
            t = b.tasks["a"] = dict(id="a", state="error", http=503, plan={})
            entry = watches.create("QA", tid="a")

            def advance(seconds):
                for k in watches.since:
                    watches.since[k] -= seconds
                watches.tick()

            advance(55)
            t["state"] = "cooldown"
            advance(60)
            t["state"] = "error"
            watches.tick()
            advance(10)
            assert entry["state"] == "waiting"
            advance(51)
            assert entry["issues"][0]["reason"] == "error"
            assert entry["issues"][0]["http"] == 503
            t.update(state="completed")
            b.studio.plans["a"] = {"ids": ["a"]}
            pending = watches.create("QA", tid="a")
            b.studio.plans.clear()
            watches.tick()
            assert pending["issues"][0]["reason"] == "integration_interrupted"
        finally:
            b.tasks.clear()
            await b.close()

    asyncio.run(run())


@pytest.mark.skipif(
    not shutil.which("node")
    or not (desktop.HOST.parent / "node_modules/@xterm/headless").exists(),
    reason="needs PTY host",
)
def test_agent_live_ack(tmp_path, monkeypatch):
    from seam.config import BinaryInfo
    from seam.isolation import SeamCredentials

    async def run():
        b = desktop.Broker(tmp_path)
        creds = SeamCredentials(
            api_key="fixture-key", upstream_url="http://127.0.0.1:1"
        )
        monkeypatch.setattr(desktop, "load_credentials", lambda *a, **k: creds)
        monkeypatch.setattr(desktop, "memory", lambda: {})

        def spawn(self, *args, **kw):
            return dict(
                engine_home=str(tmp_path),
                cwd=str(kw["cwd"]),
                program=sys.executable,
                args=[
                    "-u",
                    "-c",
                    "print('ready'); print('received', input()); input()",
                ],
                env=dict(os.environ),
            )

        monkeypatch.setattr(
            desktop.DesktopSupervisor, "_build_native_spawn_spec", spawn
        )
        b.binaries = (BinaryInfo("codex", "fake", "0", "mock"),) * 3

        async def invoke(op, **fields):
            return await b.control.execute(
                "mcp", "MCP · local", dict(type=op, **fields)
            )

        try:
            await b.start()
            created = await invoke("new", cwd=str(tmp_path), prompt="sample")
            tid = created["id"]
            t = b.tasks[tid]
            assert t["plan"]["finish"]
            for _ in range(120):
                if t.get("pid") and "ready" in (await invoke("screen", id=tid))["text"]:
                    break
                await asyncio.sleep(0.05)
            assert t.get("pid"), t.get("notice")
            revision = t["revision"]
            results = await asyncio.gather(
                *(
                    invoke("submit", id=tid, revision=revision, part=1, text=txt)
                    for txt in ("first_marker", "other_marker")
                ),
                return_exceptions=True,
            )
            assert results[0]["ok"] and isinstance(results[1], ValueError)
            for _ in range(30):
                screen = (await invoke("screen", id=tid))["text"]
                if "received" in screen:
                    break
                await asyncio.sleep(0.1)
            assert (
                "received" in screen
                and "first_marker" in screen
                and "other_marker" not in screen
            )
            assert not b.control.receipts and b.supervisors[tid].manual == 0
        finally:
            await b.close()

    asyncio.run(run())
