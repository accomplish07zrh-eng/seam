"""External agent workflows through the real desktop broker and isolated PTYs."""

import asyncio
import json
import os
import shutil
import sys
from types import SimpleNamespace

import pytest

from seam import desktop, shared
from seam.config import BinaryInfo
from seam.isolation import SeamCredentials
from test_desktop_handoff import lane
from test_shared import rpc


def spec(home):
    return dict(
        type="dispatch",
        id="build",
        cwd=str(home),
        engine="cmd" if os.name == "nt" else "shell",
        jobs=[dict(name="api"), dict(name="test", needs=["api"])],
        notify=True,
    )


def test_named_dispatch_recovery_and_guards(tmp_path):
    async def run():
        b = desktop.Broker(tmp_path)

        async def control(op, **data):
            return await b.control.execute("cli", "CLI · agent", dict(type=op, **data))

        cmd = spec(tmp_path)
        try:
            dry = await b.control.execute("cli", "CLI · agent", dict(cmd, check=True))
            assert not dry["started"] and dry["lanes"][1]["needs"] == ["api"]
            assert not b.studio.queue and not b.tasks and not b.control.watches.rows
            with pytest.raises(ValueError, match="已声明"):
                await b.control.execute(
                    "cli", "A", dict(cmd, jobs=[dict(name="api", needs=["bad"])])
                )
            with pytest.raises(ValueError, match="重复"):
                await b.control.execute(
                    "cli", "A", dict(cmd, jobs=[dict(name="x"), dict(name="x")])
                )
            a, r = await asyncio.gather(
                *(b.control.execute("cli", "CLI · agent", cmd) for _ in range(2))
            )
            assert a["ids"] == r["ids"] and r["reused"] and a["watch"] == r["watch"]
            assert b.queue.qsize() == 2 and len(b.control.watches.rows) == 1
            with pytest.raises(ValueError, match="另一份"):
                await b.control.execute(
                    "cli", "CLI · agent", dict(cmd, title="different")
                )
            assert (await control("get", id="build/api"))["id"] == a["lanes"]["api"]
            assert (await control("status", id="build"))["tasks"][1]["blockedBy"] == [
                "build/api"
            ]
            batch = dict(id="build", action="note", text="handover")
            preview = await control("apply", **batch, check=True)
            await control("note", id="build/api", text="new note")
            with pytest.raises(ValueError, match="变化"):
                await control("apply", **batch, guards=preview["targets"])
            partial = await control("apply", id="build", action="retry")
            assert not partial["ok"] and all(not v["ok"] for v in partial["results"])
            assert (
                await control(
                    "apply",
                    targets=["build/api", "build/api"],
                    action="note",
                    text="ok",
                )
            )["ok"]
            assert (await control("apply", **batch))["ok"]
            with pytest.raises(ValueError):
                await control("submit", id="build", text="do not broadcast")
            assert len((await control("list", id="build/api"))["tasks"]) == 1
            assert "build" in b.studio.options["runs"]
            for tid in a["ids"]:
                await b.stop(tid, "completed")
            b.control.runs.record_review(
                dict(ids=a["ids"], passed=False, log="test failure")
            )
            b.integration = dict(ids=["other"], passed=True)
            b.control.watches.tick()
            assert (await control("wait", watch=a["watch"], wait=0))[
                "state"
            ] == "attention"
        finally:
            await b.close()
        restored = desktop.Broker(tmp_path)
        try:
            out = await restored.control.execute("acp", "B", cmd)
            assert out["reused"] and out["ids"] == a["ids"] and not restored.tasks
            result = await restored.control.execute(
                "acp", "B", dict(type="result", id="build")
            )
            assert (
                result["state"] == "attention"
                and result["integration"]["log"] == "test failure"
            )
            assert result["tasks"][0]["ref"] == "build/api"
        finally:
            await restored.close()

    asyncio.run(run())


def test_safe_deferred_delivery(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            b = desktop.Broker(tmp_path)
            t = sup.task
            tid = t["id"]
            t.update(pid=101, state="running", inFlight=True, part=1)
            b.tasks[tid] = t
            b.supervisors[tid] = sup

            async def accept(tid, **msg):
                sent.append(msg)
                b.control.receipts[msg["token"]].set_result(True)

            sup.send = accept

            async def call(kind, **fields):
                return await b.control.execute(
                    "mcp", "MCP · test", dict(type=kind, id=tid, **fields)
                )

            try:
                result = await call("steer", text="pending_secret")
                assert result["state"] == "queued"
                assert "pending_secret" not in str(await call("status"))
                assert "pending_secret" not in str(b.control.activity.rows)
                with pytest.raises(ValueError):
                    await call("steer", text="duplicate")
                await b.control.deliver(t)
                t.update(state="idle", inFlight=False, permission=True)
                await b.control.deliver(t)
                t["permission"] = False
                sup.proxy.telemetry.last_response_has_tool_call = True
                await b.control.deliver(t)
                assert not any(m.get("text") == "pending_secret" for m in sent)
                sup.proxy.telemetry.last_response_has_tool_call = False
                sup.proxy.telemetry.last_activity_ts -= 2
                await asyncio.gather(b.control.deliver(t), b.control.deliver(t))
                assert sum(m.get("text") == "pending_secret" for m in sent) == 1
                assert (
                    not t.get("pendingInstruction")
                    and not sup.manual
                    and not sup.entered
                )
                await call("steer", text="not again")
                await call("withdraw")
                await b.control.deliver(t)
                assert "pendingInstruction" not in t
                await call("steer", text="old")
                t["part"] = 2
                await b.control.deliver(t)
                assert t["instructionError"] and not t.get("_steer")
                await call("withdraw")
                await call("steer", text="expires")
                t["_steer"]["deadline"] = 0
                await b.control.deliver(t)
                assert "超时" in t["instructionError"]
                await call("withdraw")
                await call("steer", text="override")
                ws = object()
                b.clients[ws] = {tid}
                b.send = accept_input
                await b.control.dispatch(ws, dict(type="input", id=tid, text="draft"))
                assert t["_typing"] and t["instructionError"] and not t.get("_steer")
                assert sum(m.get("type") == "submit_pty_prompt" for m in sent) == 1
            finally:
                b.tasks.clear()
                b.supervisors.clear()
                await b.close()

    async def accept_input(*args, **kw):
        pass

    asyncio.run(run())


def test_closed_result_is_protected(tmp_path):
    async def run():
        b = desktop.Broker(tmp_path)
        engine = "cmd" if os.name == "nt" else "shell"
        out = await b.control.execute(
            "cli",
            "worker",
            dict(type="dispatch", id="docs", cwd=str(tmp_path), engine=engine),
        )
        tid = out["ids"][0]

        async def close():
            pass

        b.supervisors[tid] = SimpleNamespace(
            _last_jsonl_summary=SimpleNamespace(
                last_assistant_text="answer: private_data"
            ),
            creds=SeamCredentials(api_key="private_data"),
            close=close,
        )
        b.tasks[tid].update(files=["src/a.py"], branch="test", state="completed")
        await b.stop(tid)
        await b.close()
        again = desktop.Broker(tmp_path)
        try:
            result = await again.control.execute(
                "cli", "QA", dict(type="result", id="docs")
            )
            row = result["tasks"][0]
            assert row["answer"].startswith("answer") and "private_data" not in str(
                result
            )
            assert (
                row["branch"] == "test"
                and not row["live"]
                and result["state"] == "completed"
            )
            assert row["files"] == ["src/a.py"]
            if os.name == "nt":
                assert "answer:" not in (tmp_path / "studio.json").read_text("utf8")
        finally:
            await again.close()

    asyncio.run(run())


@pytest.mark.skipif(
    not shutil.which("node")
    or not (desktop.HOST.parent / "node_modules/@xterm/headless").exists(),
    reason="needs PTY host",
)
def test_mcp_dispatch_cli_wait_acp_result(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "memory", lambda: {})

    async def run():
        service = asyncio.create_task(desktop.serve(tmp_path))
        proc = None

        async def call(op, **fields):
            return await shared.call(tmp_path, "cli", "QA", op, fields)

        try:
            for _ in range(150):
                if desktop.endpoint(tmp_path):
                    break
                await asyncio.sleep(0.05)
            args = spec(tmp_path)
            args.pop("type")
            raw = await rpc(
                tmp_path,
                "mcp",
                "tools/call",
                dict(name="seam_desktop_dispatch", arguments=args),
            )
            assert not raw["isError"], raw
            run = json.loads(raw["content"][0]["text"])
            assert run["command"].endswith(run["watch"])
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "seam.cli",
                "--seam-home",
                str(tmp_path),
                "control",
                "wait",
                "build",
                "--follow",
                "--timeout",
                "25",
                stdout=asyncio.subprocess.PIPE,
            )
            for label in ("api", "test"):
                ref = "build/" + label
                for _ in range(80):
                    task = await call("get", id=ref)
                    if task.get("pid"):
                        break
                    await asyncio.sleep(0.1)
                assert task.get("pid") and proc.returncode is None
                await call("submit", id=ref, text="echo marker_" + label)
                for _ in range(20):
                    if "marker_" + label in (await call("screen", id=ref))["text"]:
                        break
                    await asyncio.sleep(0.1)
                else:
                    pytest.fail("did not receive shell input")
                await call("stop", id=ref, completed=True)
            stdout, _ = await asyncio.wait_for(proc.communicate(), 15)
            assert (
                len(stdout.splitlines()) == 1
                and json.loads(stdout)["state"] == "completed"
            )
            assert json.loads(stdout)["result"]["done"] == 2
            result = await rpc(
                tmp_path,
                "acp",
                "_seam/control",
                dict(operation="result", params=dict(id="build")),
            )
            assert result["done"] == 2 and result["state"] == "completed"
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)

    asyncio.run(run())


def test_named_ai_preview(tmp_path, monkeypatch):
    async def run():
        b = desktop.Broker(tmp_path)
        b.binaries = (BinaryInfo("codex", "fake", "0", "mock"),) * 3
        creds = SeamCredentials(
            api_key="fixture-key", upstream_url="http://127.0.0.1:1"
        )
        monkeypatch.setattr(desktop, "load_credentials", lambda *a, **k: creds)
        try:
            cmd = dict(
                type="dispatch",
                id="release",
                cwd=str(tmp_path),
                jobs=[
                    dict(name="api", prompt="implement"),
                    dict(name="tests", prompt="test", needs=["api"]),
                ],
            )
            result = await b.control.execute("mcp", "QA", dict(cmd, check=True))
            assert result["lanes"][1]["needs"] == ["api"] and not b.tasks
            assert result["turnPolicy"]["target"] == 16
            assert all(row["turnReview"] for row in result["lanes"])
            tiny = await b.control.execute("mcp", "QA", dict(cmd, turnReview=False, check=True))
            assert "turnPolicy" not in tiny and not any(row["turnReview"] for row in tiny["lanes"])
            with pytest.raises(ValueError, match="turnReview"):
                await b.control.execute("mcp", "QA", dict(cmd, turnReview="false", check=True))
            sent = await b.control.execute("mcp", "QA", cmd)
            assert sent["turnPolicy"] == result["turnPolicy"]
            assert b.tasks[sent["ids"][0]]["plan"]["turnReview"]
            plain = await b.control.execute("acp", "QA", dict(type="new", cwd=str(tmp_path), prompt="review"))
            assert plain["turnPolicy"] == sent["turnPolicy"]
            assert b.tasks[sent["ids"][1]]["plan"]["after"] == [sent["ids"][0]]
            assert b.tasks[sent["ids"][0]]["plan"]["finish"]
        finally:
            await b.close()

    asyncio.run(run())
