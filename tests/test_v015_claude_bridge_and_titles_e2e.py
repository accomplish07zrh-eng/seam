"""Offline E2E tests for seam v0.1.5: Anthropic->Responses bridge, Claude default max effort, and clean JSONL titles."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
from aiohttp import web

from seam.anthropic_bridge import (
    ResponsesToAnthropicStreamTranslator,
    anthropic_to_responses_request,
    responses_json_to_anthropic_message,
)
from seam.handoff import is_synthetic_user_preamble, parse_native_jsonl_entries
from seam.isolation import PROXY_PLACEHOLDER_TOKEN, SeamCredentials, provision_claude_home
from seam.proxy import SeamLoopbackProxy
from seam.workspace_host import WorkspaceSupervisor


class _ResponsesOnlyMockPirten:
    """Mock upstream reproducing Pirten's exact 400 on /v1/messages and streaming OpenAI /v1/responses."""

    def __init__(self, expected_key: str = "sk-pirten-resp-only") -> None:
        self.expected_key = expected_key
        self.messages_hits = 0
        self.responses_payloads: list[dict] = []
        self.responses_headers: list[dict[str, str]] = []
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> int:
        app = web.Application()
        app.router.add_post("/v1/messages", self._reject_messages)
        app.router.add_post("/v1/responses", self._handle_responses)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def _reject_messages(self, request: web.Request) -> web.Response:
        self.messages_hits += 1
        return web.json_response(
            {"error": {"message": "本站当前不支持 /v1/messages，请改用 /v1/responses 接口"}},
            status=400,
        )

    async def _handle_responses(self, request: web.Request) -> web.StreamResponse:
        assert request.headers.get("Authorization") == f"Bearer {self.expected_key}"
        assert "x-api-key" not in {k.lower() for k in request.headers}
        self.responses_headers.append(dict(request.headers))
        body = await request.json()
        self.responses_payloads.append(body)
        raw = json.dumps(body, ensure_ascii=False)
        if "MyRealPgPass99" in raw or "Authorization: Bearer" in raw:
            return web.json_response({"error": {"message": "检测到请求包含疑似真实密钥"}}, status=400)

        want_tool = any(
            isinstance(x, dict) and x.get("type") == "function" for x in (body.get("tools") or [])
        ) and not any(
            isinstance(x, dict) and x.get("type") == "function_call_output" for x in (body.get("input") or [])
        )

        if not body.get("stream"):
            return web.json_response(
                {
                    "id": "resp_sync_1",
                    "model": body.get("model", "gpt-6.3-astra"),
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "SYNC_OK"}],
                        }
                    ],
                    "usage": {
                        "input_tokens": 10_000,
                        "input_tokens_details": {"cached_tokens": 8_000},
                        "output_tokens": 50,
                        "total_tokens": 10_050,
                    },
                }
            )

        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        events: list[dict] = [
            {"type": "response.created", "response": {"id": "resp_stream_1", "model": body.get("model")}},
            {"type": "response.reasoning_summary_text.delta", "delta": "Checking files..."},
            {"type": "response.reasoning_summary_text.done"},
            {"type": "response.output_text.delta", "delta": "Hello "},
            {"type": "response.output_text.delta", "delta": "from Responses!"},
            {"type": "response.output_text.done"},
        ]
        if want_tool:
            events.extend(
                [
                    {
                        "type": "response.output_item.added",
                        "item": {"id": "fc_1", "type": "function_call", "call_id": "toolu_01", "name": "Bash"},
                    },
                    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"command":'},
                    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '"pytest -q"}'},
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "toolu_01",
                            "name": "Bash",
                            "arguments": '{"command":"pytest -q"}',
                        },
                    },
                ]
            )
        events.append(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_stream_1",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 120_000,
                        "input_tokens_details": {"cached_tokens": 108_000},
                        "output_tokens": 420,
                        "total_tokens": 120_420,
                    },
                },
            }
        )
        for ev in events:
            await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp


def test_e2e_claude_anthropic_to_responses_auto_bridge_streaming_tools_and_dlp():
    """Claude Code /v1/messages automatically bridges to /v1/responses on 400, streaming thinking + text + tool_use."""

    async def _run():
        upstream = _ResponsesOnlyMockPirten(expected_key="sk-pirten-resp-only")
        uport = await upstream.start()
        proxy = SeamLoopbackProxy(
            SeamCredentials(
                upstream_url="http://127.0.0.1:1", api_key="different-codex-key",
                claude_upstream_url=f"http://127.0.0.1:{uport}", claude_api_key="sk-pirten-resp-only",
                claude_model="gpt-6.3-astra",
                claude_effort="max",
            ),
            dlp_guard=True,
        )
        pport = await proxy.start()
        try:
            async with aiohttp.ClientSession() as cli:
                # 1. First Claude Code turn (stream=True, effort=max, tool definition, secret in prompt)
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={
                        "x-api-key": PROXY_PLACEHOLDER_TOKEN,
                        "anthropic-version": "2023-06-01",
                        "User-Agent": "claude-cli/2.1.358",
                    },
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 16000,
                        "stream": True,
                        "output_config": {"effort": "max"},
                        "system": [{"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}}],
                        "tools": [
                            {
                                "name": "Bash",
                                "description": "Run shell",
                                "input_schema": {
                                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                                    "type": "object",
                                    "properties": {"command": {"type": "string"}},
                                    "required": ["command"],
                                },
                            }
                        ],
                        "messages": [
                            {
                                "role": "user",
                                "content": "check tests; $env:PGPASSWORD='MyRealPgPass99' Authorization: Bearer leakedTok",
                            }
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    sse_body = await resp.text()

                # Auto-detected 400 on /v1/messages and retried seamlessly over /v1/responses!
                assert upstream.messages_hits == 1
                assert len(upstream.responses_payloads) == 1
                sent1 = upstream.responses_payloads[0]
                assert sent1["model"] == "gpt-6.3-astra"
                assert sent1["instructions"] == "You are Claude Code."
                assert sent1["reasoning"]["effort"] == "xhigh"  # max -> xhigh!
                assert sent1["prompt_cache_key"].startswith("seam_cc_")
                assert "MyRealPgPass99" not in json.dumps(sent1)
                assert "leakedTok" not in json.dumps(sent1)

                # Verify valid Anthropic Messages SSE event sequence!
                assert "event: message_start" in sse_body
                assert '"type": "thinking_delta"' in sse_body
                assert "Checking files..." in sse_body
                assert '"type": "text_delta"' in sse_body
                assert "Hello " in sse_body
                assert "from Responses!" in sse_body
                assert '"type": "tool_use"' in sse_body and '"id": "toolu_01"' in sse_body
                assert '"type": "input_json_delta"' in sse_body
                assert '"stop_reason": "tool_use"' in sse_body
                assert '"cache_read_input_tokens": 108000' in sse_body
                assert "event: message_stop" in sse_body

                assert proxy.telemetry.api_calls == 1
                assert proxy.telemetry.last_input_tokens == 120_000
                assert proxy.telemetry.last_cached_tokens == 108_000
                assert proxy.telemetry.last_response_has_tool_call is True

                # 2. Second turn with tool_result -> goes straight to /v1/responses (messages_hits stays 1!)
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "stream": True,
                        "tools": [{"name": "Bash", "input_schema": {"type": "object", "properties": {}}}],
                        "messages": [
                            {"role": "user", "content": "run pytest"},
                            {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "old thought"},
                                    {"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {"command": "pytest -q"}},
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {"type": "tool_result", "tool_use_id": "toolu_01", "content": [{"type": "text", "text": "20 passed"}]}
                                ],
                            },
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    sse2 = await resp.text()
                assert upstream.messages_hits == 1  # No extra 400!
                sent2 = upstream.responses_payloads[1]
                types2 = [it["type"] for it in sent2["input"]]
                assert "function_call" in types2 and "function_call_output" in types2
                assert '"stop_reason": "end_turn"' in sse2
                assert proxy.telemetry.api_calls == 2
                assert proxy.telemetry.last_response_has_tool_call is False

                # 3. Non-streaming JSON + /v1/messages/count_tokens local fallback
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={"model": "gpt-6.3-astra", "max_tokens": 512, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
                ) as resp:
                    assert resp.status == 200
                    j = await resp.json()
                    assert j["type"] == "message" and j["content"][0]["text"] == "SYNC_OK"

                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages/count_tokens",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": "count me"}]},
                ) as resp:
                    assert resp.status == 200
                    cj = await resp.json()
                    assert cj["input_tokens"] > 0
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())


def test_claude_default_max_effort_and_synthetic_jsonl_preamble_filtering(tmp_path: Path):
    """Claude defaults to max effort and JSONL parsers ignore <local-command-caveat> / <environment_context>."""
    creds = SeamCredentials(upstream_url="https://api.pirten.com", api_key="sk-test")
    assert creds.claude_effort == "max"
    clh, cenv = provision_claude_home(proxy_port=18888, creds=creds, seam_home=tmp_path)
    settings = json.loads((clh / "settings.json").read_text(encoding="utf-8"))
    assert settings["effortLevel"] == "max"
    assert cenv["CLAUDE_CODE_EFFORT_LEVEL"] == "max"
    assert cenv["ANTHROPIC_SMALL_FAST_MODEL"] == "gpt-6.3-astra"

    sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="claude")
    assert sup.session_effort == "max"

    # Claude JSONL with /effort slash command wrappers BEFORE real prompt
    cc_jsonl = tmp_path / "cc_real.jsonl"
    cc_jsonl.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "sessionId": "cc-uuid-1", "message": {"role": "user", "content": "<local-command-caveat>The command below was run directly"}}),
                json.dumps({"type": "user", "sessionId": "cc-uuid-1", "message": {"role": "user", "content": "<command-name>/effort</command-name>"}}),
                json.dumps({"type": "user", "sessionId": "cc-uuid-1", "message": {"role": "user", "content": "<local-command-stdout>Set effort level to max</local-command-stdout>"}}),
                json.dumps({"type": "user", "sessionId": "cc-uuid-1", "message": {"role": "user", "content": "【W10 · 私人世界互动玩具】实现坐躺系统"}}),
                json.dumps({"type": "assistant", "sessionId": "cc-uuid-1", "message": {"role": "assistant", "content": [{"type": "text", "text": "收到，开始分析"}]}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sid_cc, entries_cc = parse_native_jsonl_entries("claude", cc_jsonl)
    assert sid_cc == "cc-uuid-1"
    cc_users = [e["text"] for e in entries_cc if e["role"] == "user"]
    assert cc_users == ["【W10 · 私人世界互动玩具】实现坐躺系统"]

    # Codex JSONL with <environment_context> + dual-emitted response_item & event_msg user turn
    cx_jsonl = tmp_path / "cx_real.jsonl"
    cx_jsonl.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": "cx-uuid-1"}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>\n  <cwd>D:\\dev</cwd>\n</environment_context>"}]}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "【W08 · 现有 6 款棋牌桌面质感升级】"}]}}),
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "【W08 · 现有 6 款棋牌桌面质感升级】"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sid_cx, entries_cx = parse_native_jsonl_entries("codex", cx_jsonl)
    assert sid_cx == "cx-uuid-1"
    cx_users = [e["text"] for e in entries_cx if e["role"] == "user"]
    assert cx_users == ["【W08 · 现有 6 款棋牌桌面质感升级】"]  # Filtered + deduplicated to exactly 1 turn!
    assert is_synthetic_user_preamble("<local-command-caveat>foo") is True
    assert is_synthetic_user_preamble("<environment_context>bar") is True
    assert is_synthetic_user_preamble("【W08】正常任务") is False


def test_parallel_codex_terminals_bind_distinct_thread_id_from_exclusive_proxy(tmp_path: Path):
    """Idle Codex terminal never steals another terminal's rollout JSONL; proxy observed_thread_id binds exact file."""
    ch = tmp_path / ".seam" / "codex_home" / "sessions" / "2026"
    ch.mkdir(parents=True)
    tid_a = "01a2baaa-1111-7502-859f-6e3b4edd105a"
    tid_b = "01a2baaa-2222-7502-859f-6e3b4edd105b"
    (ch / f"rollout-1-{tid_a}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": tid_a}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "【W01】任务A"}})
        + "\n",
        encoding="utf-8",
    )
    (ch / f"rollout-2-{tid_b}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": tid_b}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "【W02】任务B"}})
        + "\n",
        encoding="utf-8",
    )

    sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=tmp_path / ".seam", initial_engine="codex")
    sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
    sup._engine_home = tmp_path / ".seam" / "codex_home"
    # 1. Idle terminal (0 api_calls, no observed_thread_id) MUST NOT steal W01 or W02!
    sid0, entries0 = sup._sync_native_jsonl_metadata()
    assert sid0 is None and entries0 == []

    # 2. Once THIS terminal's exclusive proxy sniffs prompt_cache_key=tid_b, it binds strictly to W02!
    sup.proxy._observe_thread_identity(payload={"prompt_cache_key": tid_b})
    assert sup.proxy.telemetry.observed_thread_id == tid_b
    sid1, entries1 = sup._sync_native_jsonl_metadata()
    assert sid1 == tid_b
    assert any("【W02】任务B" in e["text"] for e in entries1)

