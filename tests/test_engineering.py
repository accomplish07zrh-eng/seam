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
