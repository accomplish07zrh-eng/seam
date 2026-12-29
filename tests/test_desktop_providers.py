"""Local-only provider, protocol, and recoverable history tests."""

import asyncio
import json
import os
from contextlib import asynccontextmanager

import aiohttp
from aiohttp import web
import pytest

from seam.desktop import Broker, save_connection
from seam.isolation import load_credentials, SeamCredentials
from seam.providers import check_provider, connection_url, model_ids
from seam.proxy import SeamLoopbackProxy
from seam.store import move_session, list_trashed


@asynccontextmanager
async def serve(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def test_model_formats_and_discovery(tmp_path):
    assert model_ids(
        {"data": {"models": ["a", "a", {"model": "b"}, {"name": "models/c"}, "hidden"]}}, ["hidden"]
    ) == ["a", "b", "c"]
    assert model_ids(["a", "b"], []) == ["a", "b"]
    assert connection_url("https://example.test/path/v1/chat/completions/") == "https://example.test/path"

    async def run():
        received = []

        async def upstream(req):
            received.append((req.path, req.headers, req.query))
            if req.path.startswith("/redirect"):
                return web.Response(status=302, headers={"Location": "/leak"})
            if req.path.startswith("/error"):
                return web.Response(status=403, text="do-not-reflect")
            if req.path == "/v1beta/models":
                if req.query.get("pageToken") == "two":
                    return web.json_response({"models": [{"name": "models/b"}]})
                return web.json_response({"models": [{"name": "models/a"}], "nextPageToken": "two"})
            return web.json_response({"data": [{"id": "c"}]})

        async with serve(upstream) as url:
            save_connection(
                tmp_path, dict(engine="gemini", key="unit-gemini", url=url + "/v1beta", model="models/a")
            )
            creds = load_credentials(tmp_path, inherit=False)
            snapshot = (tmp_path / "secrets.json").read_bytes()
            result = await check_provider(creds, dict(type="models", engine="gemini"))
            assert result["models"] == ["a", "b"]
            assert received[-1][1]["x-goog-api-key"] == "unit-gemini"
            assert creds.gemini_model == "a"
            draft = dict(
                type="models", engine="claude", url=url + "/v1/messages", format="messages", key="local-draft"
            )
            assert (await check_provider(creds, draft))["models"] == ["c"]
            assert received[-1][1]["x-api-key"] == "local-draft"
            assert "Authorization" not in received[-1][1]
            assert not (
                await check_provider(creds, dict(type="models", engine="gemini", url=url + "/other"))
            )["ok"]
            assert len(received) == 3
            for path in ("/redirect", "/error"):
                result = await check_provider(creds, dict(draft, url=url + path))
                assert not result["ok"] and "do-not-reflect" not in str(result)
            assert len(received) == 5
            await check_provider(
                creds, dict(type="probe", addressOnly=True, engine="gemini", url=url + "/other")
            )
            assert "x-goog-api-key" not in received[-1][1] and "Authorization" not in received[-1][1]
            assert snapshot == (tmp_path / "secrets.json").read_bytes()

    asyncio.run(run())


@pytest.mark.parametrize("engine", ["codex", "claude", "gemini"])
@pytest.mark.parametrize("stream", [False, True])
def test_chat_roundtrip(tmp_path, engine, stream):
    async def run():
        received = []

        async def upstream(req):
            received.append((req.path, req.headers, await req.json()))
            usage = dict(prompt_tokens=37, completion_tokens=4, prompt_tokens_details={"cached_tokens": 8})
            function = dict(name="lookup", arguments='{"n":1}')
            call = dict(id="call_1", type="function", function=function)
            if not stream:
                return web.json_response(
                    dict(
                        choices=[
                            dict(message=dict(content="你好", tool_calls=[call]), finish_reason="tool_calls")
                        ],
                        usage=usage,
                    )
                )
            chunks = [
                dict(choices=[dict(delta=delta)])
                for delta in [
                    {"content": "你"},
                    {"content": "好"},
                    {
                        "tool_calls": [
                            dict(index=0, id="call_1", function=dict(name="lookup", arguments='{"n":'))
                        ]
                    },
                    {"tool_calls": [dict(index=0, function=dict(arguments="1}"))]},
                ]
            ]
            chunks += [
                dict(choices=[dict(delta={}, finish_reason="tool_calls")]),
                dict(usage=usage, choices=[]),
            ]
            text = (
                "".join("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            )
            return web.Response(text=text, content_type="text/event-stream")

        async with serve(upstream) as base:
            save_connection(
                tmp_path,
                dict(
                    engine=engine, format="chat", url=base + "/proxy/v1", key="mock-" + engine, model="unit"
                ),
            )
            proxy = SeamLoopbackProxy(load_credentials(tmp_path, inherit=False))
            proxy.engine = engine
            await proxy.start()
            schema = {"type": "object"}
            if engine == "codex":
                path = "/v1/responses"
                body = dict(
                    model="unit",
                    stream=stream,
                    input="test",
                    tools=[dict(type="function", name="lookup", parameters=schema)],
                )
            elif engine == "claude":
                path = "/v1/messages"
                body = dict(
                    model="unit",
                    stream=stream,
                    messages=[dict(role="user", content="test")],
                    tools=[dict(name="lookup", input_schema=schema)],
                )
            else:
                path = "/v1beta/models/unit:" + (
                    "streamGenerateContent?alt=sse" if stream else "generateContent"
                )
                body = dict(
                    contents=[dict(role="user", parts=[{"text": "test"}])],
                    tools=[dict(functionDeclarations=[dict(name="lookup", parameters=schema)])],
                )
            try:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        proxy.base_url + path, json=body, headers={"x-api-key": "ignored"}
                    ) as resp:
                        text = await resp.text()
                        assert resp.status == 200
                        if stream:
                            assert {
                                "codex": "response.completed",
                                "claude": "message_stop",
                                "gemini": "usageMetadata",
                            }[engine] in text
                            assert "lookup" in text and "failed" not in text
                        else:
                            msg = json.loads(text)
                            if engine == "codex":
                                assert msg["output"][1]["arguments"] == '{"n":1}'
                            elif engine == "claude":
                                assert msg["content"][1]["input"] == {"n": 1}
                            else:
                                assert msg["candidates"][0]["content"]["parts"][1]["functionCall"][
                                    "args"
                                ] == {"n": 1}
                [(route, headers, payload)] = received
                assert route == "/proxy/v1/chat/completions"
                assert headers["Authorization"] == "Bearer mock-" + engine
                assert "x-api-key" not in headers and "x-goog-api-key" not in headers
                assert payload["messages"][-1]["content"] == "test" and payload["model"] == "unit"
                assert payload["tools"][0]["function"]["name"] == "lookup"
                t = proxy.telemetry
                assert (
                    t.api_calls,
                    t.in_flight,
                    t.last_input_tokens,
                    t.last_cached_tokens,
                    t.last_response_has_tool_call,
                ) == (1, 0, 37, 8, True)
            finally:
                await proxy.stop()

    asyncio.run(run())


def test_trash_restore_protects_occupied_and_collisions(tmp_path):
    async def run():
        class Window:
            async def send_json(self, msg):
                self.last = msg

        broker, window = Broker(tmp_path), Window()
        try:
            ids = ["unit-a", "unit-b", "unit-c", "unit-d"]
            for sid in ids:
                d = tmp_path / "sessions" / sid
                d.mkdir(parents=True)
                (d / "session.json").write_text(json.dumps(dict(session_id=sid, parts=[dict(api_calls=1)])))
            (d / "owner.lock").write_text(json.dumps(dict(pid=os.getppid())))
            broker.tasks["pending"] = dict(sid=ids[2], state="queued")
            await broker.dispatch(window, dict(type="trash_sessions", ids=ids + ["../outside", ids[0]]))
            assert {r["session_id"] for r in window.last["rows"]} == set(ids[2:])
            assert len(list_trashed(tmp_path)) == 2
            collision = tmp_path / "sessions" / ids[0]
            collision.mkdir()
            with pytest.raises(ValueError):
                move_session(tmp_path, ids[0], restore=True)
            collision.rmdir()
            await broker.dispatch(window, dict(type="restore_sessions", ids=ids[:2], trash=True))
            assert not window.last["rows"]
            await broker.dispatch(window, dict(type="history"))
            assert len(window.last["rows"]) == 4
        finally:
            broker.guard.close()

    asyncio.run(run())


def test_chat_tool_history_and_truncated_stream():
    from seam.chat_bridge import ChatReply, chat_request

    tool = dict(type="function", name="lookup", parameters={"type": "object"})
    req = dict(
        input=[
            dict(role="developer", content="rule"),
            dict(role="user", content="question"),
            dict(type="function_call", namespace="docs", name="lookup", call_id="one", arguments="{}"),
            dict(type="function_call_output", call_id="one", output="result"),
        ],
        tools=[dict(type="namespace", name="docs", tools=[tool])],
    )
    out, custom, ns = chat_request("codex", req, "unit", True)
    assert [m["role"] for m in out["messages"]] == ["system", "user", "assistant", "tool"]
    assert out["messages"][2]["tool_calls"][0]["function"]["name"] == "docs__lookup"
    assert out["messages"][3]["tool_call_id"] == "one"
    reply = ChatReply("codex", "unit", custom, ns)
    reply.feed(dict(choices=[dict(delta=dict(content="part"))]))
    with pytest.raises(ValueError):
        reply.finish()
    call = dict(index=0, id="two", function=dict(name="docs__lookup", arguments="{}"))
    reply.feed(dict(choices=[dict(delta=dict(tool_calls=[call]), finish_reason="tool_calls")]))
    reply.finish()
    assert reply.response["output"][1]["namespace"] == "docs"
    assert reply.response["output"][1]["name"] == "lookup"
    with pytest.raises(ValueError):
        chat_request("codex", dict(req, previous_response_id="old"), "unit", True)


def test_explicit_claude_protocol():
    for fmt, want in [("auto", True), ("responses", True), ("messages", False)]:
        proxy = SeamLoopbackProxy(
            SeamCredentials(claude_format=fmt, claude_upstream_url="https://api.pirten.com")
        )
        assert proxy._should_preemptively_bridge_anthropic({"model": "gpt-unit"}) is want
