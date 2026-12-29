"""Exercise real PTYs with no model traffic, even when local credentials exist."""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import aiohttp
import pytest

from seam.config import BinaryInfo
from seam.desktop import Broker, DesktopSupervisor, HOST, clean_env, pressure, serve
from seam.handoff import parse_native_jsonl_summary
from seam.store import SessionStore

needs_host = pytest.mark.skipif(
    not shutil.which("node") or not (HOST.parent / "node_modules/@xterm/addon-serialize").exists(),
    reason="install host-node dependencies first",
)


def test_pressure_and_secret_boundary():
    assert pressure({"free": 510, "available": 2000})
    assert pressure({"free": 1000, "available": 512})
    assert not pressure({"free": 1000, "available": 2000})
    assert clean_env({"SEAM_DESKTOP_KEY": "x", "SEAM_API_KEY": "x", "TERM": "t"}) == {"TERM": "t"}


def test_counters_across_full_log(tmp_path):
    entries = []
    for i in range(8):
        entries += [
            {"type": "event_msg", "payload": {"type": "agent_message", "message": str(i)}},
            {"type": "response_item", "payload": {"role": "assistant", "content": str(i)}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "read"}},
        ]
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    result = parse_native_jsonl_summary("codex", path, limit=3)
    assert (result.assistant_replies, result.tool_calls) == (8, 8)
    assert len(result.entries) == 3


def test_exact_resume_with_budget(tmp_path):
    async def run():
        store = SessionStore(cwd=tmp_path, seam_home=tmp_path, engine="codex")
        store.record_part(dict(part_index=4, status="active", thread_id="original", api_calls=61,
                               last_input_tokens=121000, user_turns=3, auto_user_turns=1))
        store.release_ownership()
        broker = Broker(tmp_path)
        tid = broker.add(dict(sid=store.session_id))
        with pytest.raises(ValueError):
            broker.add(dict(sid=store.session_id))
        with pytest.raises(ValueError):
            broker.add(dict(sid=store.session_id[-4:]))
        fake = BinaryInfo("codex", "fake", "0", "mock")
        sup = DesktopSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="codex", binaries=(fake,)*3)
        sent = []

        async def capture(tid, **msg):
            sent.append(msg)

        try:
            await sup.start(broker.tasks[tid], capture, store.session_id)
            assert sent[0]["args"][-1] == "original"
            assert sup.part_index == 4
            assert sup.proxy.telemetry.api_calls == 61
            assert sup.proxy.telemetry.last_input_tokens == 121000
            assert sup._part_auto_user_turns == 1
            assert not sup.guard_two_turns
            sup.proxy.telemetry.last_input_tokens = 220000
            assert not sup._auto_ready()
            sup.manual = 2
            from types import SimpleNamespace
            sup._last_jsonl_summary = SimpleNamespace(assistant_replies=8, tool_calls=7)
            assert not sup._auto_ready()
            sup._last_jsonl_summary.tool_calls += 1
            assert sup._auto_ready()
            sup._last_jsonl_summary = None
        finally:
            await sup.close()

    asyncio.run(run())


async def until(ws, check):
    async def receive():
        while True:
            msg = await ws.receive_json()
            assert msg["type"] != "error", msg
            if check(msg):
                return msg
    return await asyncio.wait_for(receive(), 20)


@needs_host
def test_17_real_terminals_disconnect_reconnect(tmp_path, monkeypatch):
    monkeypatch.setattr("seam.desktop.memory", lambda: {})
    async def run():
        service = asyncio.create_task(serve(tmp_path))
        try:
            for _ in range(100):
                if (tmp_path / "desktop.json").exists():
                    break
                await asyncio.sleep(.05)
            info = json.loads((tmp_path / "desktop.json").read_text())
            url = f"http://127.0.0.1:{info['port']}/desktop"
            async with aiohttp.ClientSession() as client:
                async with client.ws_connect(url) as bad:
                    await bad.send_json({"key":"wrong"})
                    assert (await bad.receive()).type == aiohttp.WSMsgType.CLOSE
                async with client.ws_connect(url) as ws:
                    await ws.send_json({"key":info["key"]})
                    await ws.send_json(dict(type="new", engine="cmd" if os.name=="nt" else "shell",
                                            cwd=str(tmp_path), title="task", count=17))
                    ready = await until(ws, lambda m: m["type"]=="tasks" and len(m["tasks"])==17
                                        and all(t.get("pid") for t in m["tasks"]))
                    tasks = ready["tasks"]
                    assert len({t["pid"] for t in tasks}) == 17
                    ids = [t["id"] for t in tasks]
                    await ws.send_json(dict(type="view", ids=[ids[0],ids[-1]]))
                    for tid in (ids[0],ids[-1]):
                        await ws.send_json(dict(type="input", id=tid, text="echo marker_"+tid+"\r"))
                    found = set()
                    while len(found)<2:
                        data = await until(ws, lambda m: "marker_" in m.get("data",""))
                        assert "marker_"+data["id"] in data["data"]
                        found.add(data["id"])
                async with client.ws_connect(url) as ws:
                    await ws.send_json({"key":info["key"]})
                    live = await until(ws, lambda m:m["type"]=="tasks")
                    assert [t["pid"] for t in live["tasks"]] == [t["pid"] for t in tasks]
                    await ws.send_json(dict(type="view", ids=[ids[-1]]))
                    snap = await until(ws, lambda m:m["type"]=="snapshot")
                    assert "marker_"+ids[-1] in snap["data"]
                    assert ids[0] not in snap["data"]
                    for tid in ids:
                        await ws.send_json(dict(type="stop",id=tid))
                    await until(ws,lambda m:m["type"]=="tasks" and not m["tasks"])
        finally:
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)

    asyncio.run(run())


@needs_host
def test_handoff_stitches_real_pty_output(tmp_path):
    async def run():
        broker = Broker(tmp_path)
        await broker.start()
        messages = asyncio.Queue()
        class View:
            closed = False
            async def send_str(self, data):
                msg = json.loads(data)
                if msg["type"] != "tasks":
                    await messages.put(msg)
        view = View()
        broker.clients[view] = {"lane"}
        broker.tasks["lane"] = {"id":"lane"}
        try:
            for part in (1, 2):
                await broker.send("lane", type="spawn_pty", program=sys.executable,
                                  args=["-u","-c",f"print('part{part}');input()"], cwd=str(tmp_path),
                                  part_index=part, env=dict(os.environ), divider_label="handoff")
                text = ""
                while f"part{part}" not in text:
                    msg = await asyncio.wait_for(messages.get(), 7)
                    text += msg.get("data","")
            assert "part1" in text and "handoff" in text and "part2" in text
            assert text.index("part1") < text.index("part2")
        finally:
            await broker.close()
    asyncio.run(run())


def test_portable_gemini_resolves_node_before_changing_cwd(tmp_path, monkeypatch):
    from seam.config import discover_gemini_binary
    monkeypatch.chdir(tmp_path)
    (tmp_path / "node.exe").touch()
    js = tmp_path / "runtime/gemini/node_modules/@google/gemini-cli/bundle/gemini.js"
    js.parent.mkdir(parents=True)
    js.touch()
    monkeypatch.setattr("seam.config.shutil.which", lambda name: "./node.exe" if name=="node.exe" else None)
    monkeypatch.setattr("seam.config._probe_version", lambda *args, **kw: "1.0")
    binary = discover_gemini_binary(tmp_path)
    assert binary.executable == str(tmp_path / "node.exe")
