"""Exercise isolated local provider configuration without touching a user's credentials."""
import asyncio
import json

import aiohttp
import pytest

from mock_pirten import MockPirtenServer
from seam.desktop import Broker, clean_env, connections, save_connection
from seam.isolation import build_isolated_env, load_credentials
from seam.proxy import SeamLoopbackProxy


def test_separate_legacy_credentials_and_partial_updates(tmp_path, monkeypatch):
    path = tmp_path / "secrets.json"
    for key in ("SEAM_CLAUDE_API_KEY", "SEAM_GEMINI_UPSTREAM_URL", "SEAM_GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    path.write_text(json.dumps(dict(api_key="legacy-codex", upstream_url="https://original.test",
                                    gemini_api_key="original-gemini", custom="preserve")))
    assert not load_credentials(tmp_path).connection("claude")[1]
    save_connection(tmp_path, dict(engine="codex", key="new-codex", url="https://new.test"))
    assert load_credentials(tmp_path).connection("gemini") == ("https://original.test", "original-gemini")
    save_connection(tmp_path, dict(engine="claude", key="new-claude", url="https://cc.test"))
    save_connection(tmp_path, dict(engine="codex", key="", url="https://new.test"))
    assert load_credentials(tmp_path).connection("codex") == ("https://new.test", "new-codex")
    old = path.read_bytes()
    for url in ["https://other.test", "http://external.test", "https://user:pw@example.test",
                "https://other.test?key=private", "file:///C:/seam"]:
        with pytest.raises(ValueError):
            save_connection(tmp_path, dict(engine="claude", url=url, key="" if url=="https://other.test" else "new-key"))
    assert path.read_bytes() == old
    for var in ("SEAM_API_KEY", "SEAM_CLAUDE_API_KEY", "SEAM_GEMINI_API_KEY", "SEAM_DESKTOP_KEY"):
        monkeypatch.setenv(var, "from-env")
        assert var not in build_isolated_env({})
        assert var not in clean_env({var:"from-env"})
    save_connection(tmp_path, dict(engine="gemini", clear=True))
    assert not load_credentials(tmp_path).connection("gemini")[1]
    assert load_credentials(tmp_path).connection("claude") == ("https://cc.test", "new-claude")
    assert json.loads(path.read_text())["custom"] == "preserve"
    assert [row["configured"] for row in connections(tmp_path)] == [True, True, False]


def test_three_live_connections_only_use_their_own_credentials(tmp_path):
    async def run():
        class Window:
            async def send_json(self, msg):
                assert set(msg)=={"type", "rows", "saved", "profile"}
                for row in msg["rows"]:
                    assert set(row)=={"engine", "url", "configured", "model", "format"}
                assert "test-credential" not in json.dumps(msg)

        broker, window = Broker(tmp_path), Window()
        mocks = {e:MockPirtenServer(expected_key="test-credential-"+e) for e in ("codex", "claude", "gemini")}
        proxies = {}
        try:
            for engine, upstream in mocks.items():
                await upstream.start()
                await broker.dispatch(window, dict(type="save_connection",engine=engine,
                    url=f"http://127.0.0.1:{upstream.port}",key=upstream.expected_key))
            await broker.dispatch(window, dict(type="connections"))
            for engine in mocks:
                proxy = SeamLoopbackProxy(load_credentials(tmp_path))
                proxy.engine = engine
                await proxy.start()
                proxies[engine] = proxy
            async with aiohttp.ClientSession() as client:
                async def post(engine,path,payload):
                    async with client.post(proxies[engine].base_url+path,json=payload) as resp:
                        await resp.read()
                        return resp.status
                codes = await asyncio.gather(
                    post("codex","/v1/responses",{"model":"mock","input":"test"}),
                    post("claude","/v1/messages",{"model":"mock","messages":[]}),
                    post("gemini","/v1beta/models/mock:generateContent?key=ignored",{"contents":[]}))
                assert codes == [200]*3
                assert await post("codex","/v1/messages",{}) == 403
                assert await post("claude","/v1/responses",{}) == 403
                assert await post("gemini","/v1/responses",{}) == 403
                assert mocks["codex"].received_auth_headers == ["Bearer test-credential-codex"]
                assert mocks["claude"].received_auth_headers == ["Bearer test-credential-claude"]
                assert mocks["gemini"].received_gemini_auth_headers == ["test-credential-gemini"]
                await broker.dispatch(window, dict(type="save_connection",engine="claude",clear=True))
                assert proxies["claude"].creds.claude_api_key == mocks["claude"].expected_key
                await proxies["claude"].stop()
                fresh = proxies["claude"] = SeamLoopbackProxy(load_credentials(tmp_path))
                fresh.engine = "claude"
                await fresh.start()
                assert await post("claude","/v1/messages",{}) == 401
                assert len(mocks["claude"].received_auth_headers)==1
        finally:
            for proxy in proxies.values():
                await proxy.stop()
            for mock in mocks.values():
                await mock.stop()
            broker.guard.close()

    asyncio.run(run())
