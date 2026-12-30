"""Nested Codex clients sometimes inherit CODEX_HOME and nothing else."""

import asyncio
import json
import uuid
from pathlib import Path

import aiohttp

from seam.isolation import SeamCredentials, provision_codex_home
from seam.proxy import SeamLoopbackProxy
from tests.mock_pirten import MockPirtenServer
from tests.test_desktop_handoff import lane


def child_url(home):
    config = (Path(home) / "config.toml").read_text(encoding="utf8")
    return json.loads(next(line.split("=", 1)[1] for line in config.splitlines() if line.startswith("base_url =")))


def test_sixteen_parallel_homes_and_stale_routes(tmp_path):
    async def run():
        server = MockPirtenServer()
        proxies = []
        try:
            port = await server.start()
            creds = SeamCredentials(api_key=server.expected_key, upstream_url=f"http://127.0.0.1:{port}")
            homes = []
            for i in range(16):
                proxy = SeamLoopbackProxy(creds)
                proxies.append(proxy)
                await proxy.start()
                home, env = provision_codex_home(
                    proxy_port=proxy.port, creds=creds, seam_home=tmp_path, trust_cwd=tmp_path,
                    lane_id=f"lane-{i}", child_path=proxy.new_codex_child_path(), model_override=f"model-{i}",
                )
                assert env["CODEX_HOME"] == str(home)
                assert env["OPENAI_BASE_URL"] == child_url(home)
                homes.append(home)
            assert len(set(homes)) == 16
            assert not (tmp_path / "codex_home" / "config.toml").exists()
            async with aiohttp.ClientSession() as client:
                async def send(i):
                    # Read the file only after the final lane writes its configuration.
                    url = child_url(homes[i])
                    assert url.startswith(proxies[i].base_url + "/")
                    config = (homes[i] / "config.toml").read_text(encoding="utf8")
                    assert f'model = "model-{i}"' in config and creds.api_key not in config
                    async with client.post(url + "/responses", json={"input": str(i)}) as resp:
                        assert resp.status == 200
                        await resp.read()
                await asyncio.gather(*(send(i) for i in range(16)))
                assert all(p.telemetry.child_calls == 1 and p.telemetry.api_calls == 0 for p in proxies)
                old = child_url(homes[0])
                for wrong in (old.replace(proxies[0].base_url, proxies[1].base_url), old):
                    proxies[0].new_codex_child_path()
                    async with client.post(wrong + "/responses", json={"input": "late"}) as resp:
                        assert resp.status == 404
                assert len(server.received_payloads) == 16
        finally:
            for proxy in proxies:
                await proxy.stop()
            await server.stop()

    asyncio.run(run())


def test_child_websocket_budget_and_main_handoff_independence(tmp_path):
    async def run():
        server = MockPirtenServer()
        port = await server.start()
        try:
            async with lane(tmp_path) as (sup, sent), aiohttp.ClientSession() as client:
                proxy = sup.proxy
                proxy.creds = SeamCredentials(api_key=server.expected_key, upstream_url=f"http://127.0.0.1:{port}")
                usage = []
                proxy.record_tokens = lambda i, o: usage.append((i, o))
                url = child_url(sent[0]["env"]["CODEX_HOME"])
                assert url != proxy.base_url + "/v1"
                assert f'model_providers.seam.base_url="{proxy.base_url}/v1"' in sent[0]["args"]
                tid = str(uuid.uuid4())
                async with client.ws_connect(url + "/responses", headers={"session_id": tid}) as ws:
                    await ws.send_json(dict(type="response.create", model="other", prompt_cache_key=tid))
                    assert (await ws.receive_json())["type"] == "response.completed"
                async with client.post(url + "/responses", json={"input": "[TRIGGER_COMPACT_400]"}) as resp:
                    assert resp.status == 400
                t = proxy.telemetry
                assert usage == [(64000, 420)]
                assert (t.child_calls, t.child_input_tokens, t.child_output_tokens) == (1, 64000, 420)
                assert not t.observed_thread_ids and t.active_model != "other"
                assert not t.api_calls and not t.last_input_tokens and not t.last_status_code and not t.last_limit_reason
                await sup._push_hud_state()
                assert sup.task["childCalls"] == 1 and sup.task["lifetimeInput"] == 64000
                assert sup.task["lifetimeOutput"] == 420 and len(sent) == 1
                proxy.reserve_request = lambda: "stop"
                async with client.post(url + "/responses", json={"input": "budget"}) as resp:
                    assert resp.status == 402
                assert t.child_calls == 1 and len(server.received_payloads) == 1
                proxy.reserve_request = None
                main = str(uuid.uuid4())
                async with client.post(proxy.base_url + "/v1/responses", json={"prompt_cache_key": main}) as resp:
                    await resp.read()
                assert t.observed_thread_ids == [main] and t.api_calls == 1
                assert t.last_input_tokens == 50000 and t.child_calls == 1
                sup._persist_active_part(status="active")
                part = sup.store.load_state()["parts"][-1]
                assert part["child_calls"] == 1 and part["api_calls"] == 1
                proxy.reset_part_telemetry()
                assert not proxy.telemetry.child_calls and not proxy.telemetry.child_input_tokens
        finally:
            await server.stop()

    asyncio.run(run())


def test_legacy_resume_seeds_only_requested_rollout_once(tmp_path):
    shared = tmp_path / "codex_home"
    folder = shared / "sessions" / "2026"
    folder.mkdir(parents=True)
    ids = [str(uuid.uuid4()) for _ in range(2)]
    for tid in ids:
        (folder / f"rollout-{tid}.jsonl").write_text(
            json.dumps(dict(type="session_meta", payload=dict(id=tid))) + "\n", encoding="utf8")
    opts = dict(seam_home=tmp_path, creds=SeamCredentials(api_key="test"), lane_id="one", resume_thread=ids[0])
    home, _ = provision_codex_home(proxy_port=31234, **opts)
    log, = (home / "sessions").rglob("*.jsonl")
    assert ids[0] in log.name
    log.write_text("resumed", encoding="utf8")
    home2, _ = provision_codex_home(proxy_port=31235, **opts)
    assert home == home2 and log.read_text(encoding="utf8") == "resumed"
    assert ids[0] in (folder / log.name).read_text(encoding="utf8")
    assert ":31235/" in child_url(home2)
