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


def test_recent_output_expires_without_affecting_stall_detection(tmp_path):
    b = Broker(tmp_path)
    b.owners = dict.fromkeys(["a", "b", "c", "d"], object())
    b.pulses = {"a": (10, 4), "b": (10, 128), "c": (10, 1024), "d": (9, 300), "gone": (10, 50)}
    b.tasks["a"] = {"outputAt": 4}
    assert b.recent_output(11) == {"a": 1, "b": 2, "c": 3}
    assert b.recent_output(12) == {}
    assert b.tasks["a"]["outputAt"] == 4
    b.studio.update_layout({"quietWave": True}, [], "test#1")
    assert b.studio.layouts["test#1"]["quietWave"] is True
    assert "quietWave" not in b.studio.layout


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
            sup.proxy.telemetry.last_input_tokens = sup.thresholds.soft_tokens + 5000
            assert not sup._auto_ready()
            sup.manual = 2
            from types import SimpleNamespace
            sup._last_jsonl_summary = SimpleNamespace(assistant_replies=8, tool_calls=7, total_user_turns=3)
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
                    # A separate wall must receive live, redacted output without attaching or resizing.
                    async with client.ws_connect(url) as wall:
                        await wall.send_json({"key":info["key"]})
                        await wall.send_json(dict(type="watch",ids=ids))
                        await wall.send_json(dict(type="input",id=ids[0],text="echo BLOCKED_INPUT\r"))
                        await wall.send_json(dict(type="resize",id=ids[0],cols=17,rows=5))
                        await ws.send_json(dict(type="view",ids=ids))
                        for tid in ids:
                            await ws.send_json(dict(type="input",id=tid,text="echo preview_"+tid+"\r"))
                        # A client with no view or wall subscription sees only activity levels.
                        async with client.ws_connect(url) as island:
                            await island.send_json({"key":info["key"], "pulse":True})
                            pulse = await until(island, lambda m: m["type"]=="pulse" and len(m["lanes"])==17)
                            assert set(pulse) == {"type", "lanes"}
                            assert set(pulse["lanes"]) == set(ids)
                            assert set(pulse["lanes"].values()) <= {1,2,3}
                            await until(island, lambda m: m["type"]=="pulse" and not m["lanes"])
                        seen = set()
                        while len(seen) < len(ids):
                            msg = await until(wall, lambda m: m["type"] == "preview" and "preview_" in m["text"])
                            assert "preview_"+msg["id"] in msg["text"]
                            assert "BLOCKED_INPUT" not in msg["text"]
                            seen.add(msg["id"])
                        await wall.send_json(dict(type="watch",ids=[ids[0]]))
                        token = "sk-test-" + "X" * 25
                        await ws.send_json(dict(type="input",id=ids[0],text="echo changed "+token+"\r"))
                        updated = await until(wall, lambda m: m["type"]=="preview" and "changed" in m["text"])
                        assert token not in updated["text"]
                        assert updated["id"] == ids[0]
                        async with client.ws_connect(url) as mirror:
                            await mirror.send_json({"key":info["key"]})
                            await mirror.send_json(dict(type="watch",ids=[ids[0]]))
                            cached = await until(mirror, lambda m: m["type"]=="preview")
                            assert "changed" in cached["text"]
                            await wall.send_json(dict(type="watch",ids=[]))
                            await ws.send_json(dict(type="input",id=ids[0],text="echo still_live\r"))
                            await until(mirror, lambda m: m["type"]=="preview" and "still_live" in m["text"])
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

def test_desktop_independent_settings_rollover_and_resume(tmp_path):
    async def run():
        broker = Broker(tmp_path)
        fake = BinaryInfo("codex", "fake", "0", "mock")
        prefs = tmp_path / "prefs.json"
        prefs.write_text('{"max_auto_rollovers": 9, "soft_calls": 88}')
        initial = prefs.read_bytes()
        sent = []

        async def capture(tid, **msg):
            sent.append(msg)

        class Client:
            closed = False
            async def send_json(self, row):
                assert row == dict(type="created", batch=True)

        async def boot(tid):
            t = broker.tasks[tid]
            sup = DesktopSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="codex", binaries=(fake,)*3)
            broker.supervisors[tid] = sup
            await sup.start(t, capture, t.get("sid"))
            t.update(state="idle")
            return sup

        async def configure(tid, **fields):
            await broker.dispatch(None, dict(type="action", id=tid, name="configure", arg=fields))

        await broker.dispatch(Client(), dict(type="new", engine="codex", cwd=str(tmp_path), count=2,
            settings=dict(limit=1, auto=True, goalEnabled=True, goal="ship it", softCalls=80, softTokens=198000)))
        a, b = broker.tasks
        first, second = await boot(a), await boot(b)
        try:
            assert first._active_pinned_goal() == second._active_pinned_goal() == "ship it"
            assert first.thresholds.soft_calls == 80
            assert first.thresholds.soft_tokens == 198000
            assert "ship it" in str(sent[0]["args"])
            from seam.handoff import NativeJsonlSummary
            first._last_jsonl_summary = NativeJsonlSummary("original", 2, "ship it", "continue", "", False,
                                                           [], [], [], assistant_replies=6, tool_calls=10)
            first.proxy.telemetry.api_calls = 80
            await first._rollover_native_part(reason="calls=80", is_auto=True)
            assert first.auto_used == 1 and not first._has_auto_budget()
            assert broker.tasks[a]["used"] == 1
            broker.tasks[a]["state"] = "idle"
            first.native_thread_id = "original"
            first.proxy.telemetry.api_calls = 33
            first.manual = 2
            first._last_jsonl_summary = NativeJsonlSummary("original", 2, "ship it", "continue", "", False, [], [], [], assistant_replies=6, tool_calls=10)
            first._on_proxy_error(400, "", "context")
            assert "上游已停止" in first.notice
            first._last_jsonl_summary = None
            await configure(a, goalEnabled=False, auto=False, softCalls=75)
            assert first._active_pinned_goal() is None and first.pinned_goal == "ship it"
            assert not broker.tasks[a]["goalEnabled"] and broker.tasks[a]["goal"] == "ship it"
            assert second.goal_enabled and second.auto_enabled and second.auto_used == 0
            assert second.thresholds.soft_calls == 80
            sid = first.store.session_id
            await first.close()
            broker.tasks.pop(a)
            broker.supervisors.pop(a)
            resumed_id = broker.add(dict(sid=sid))
            restored = await boot(resumed_id)
            assert restored.native_thread_id == "original"
            assert not restored.auto_enabled and restored.auto_used == 1
            assert not restored._has_auto_budget()
            assert not restored.goal_enabled and restored.pinned_goal == "ship it"
            assert restored.thresholds.soft_calls == 75
            assert "ship it" not in str(sent[-1]["args"])
            await configure(resumed_id, goalEnabled=True, auto=True, limit=-1)
            assert restored._active_pinned_goal() == "ship it" and restored._has_auto_budget()
            await configure(resumed_id, limit=1000)
            assert restored.max_auto_rollovers == 1000 and restored.auto_used == 1
            await configure(resumed_id, limit=0)
            assert not restored.auto_enabled
            await broker.dispatch(None, dict(type="action", id=resumed_id, name="toggle_auto"))
            assert restored.auto_enabled and restored.max_auto_rollovers > 0
            restored._on_user_turn()
            assert restored.auto_used == 1
            restored.entered = True
            restored._on_user_turn()
            assert restored.auto_used == 0 and restored.store.load_state()["desktop_auto_used"] == 0
            assert prefs.read_bytes() == initial
        finally:
            for sup in broker.supervisors.values():
                await sup.close()

    asyncio.run(run())


def test_desktop_defaults_and_invalid_settings(tmp_path):
    from seam.desktop import desktop_defaults, validate_settings
    assert desktop_defaults(tmp_path) == dict(auto=True, limit=5, softCalls=0, softTokens=0)
    (tmp_path / "prefs.json").write_text('{"max_auto_rollovers":0,"soft_calls":99,"soft_tokens":50000}')
    assert desktop_defaults(tmp_path) == dict(auto=False, limit=0, softCalls=99, softTokens=50000)
    for fields in [None, {"limit": -2}, {"limit": True}, {"limit": 3.5}, {"auto": "yes"}, {"softCalls": 141},
                   {"softTokens": 1000001}, {"goal": False}, {"used": 4}, {"manual": 2}]:
        with pytest.raises(ValueError):
            validate_settings(fields)
