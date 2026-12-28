"""Offline mock upstream Pirten server supporting OpenAI Responses (HTTP SSE + WS), Anthropic Messages & Gemini GenerateContent."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import WSMsgType, web


class MockPirtenServer:
    def __init__(
        self,
        expected_key: str = "sk-real-pirten-test-key",
        expected_gemini_key: str | None = None,
    ) -> None:
        self.expected_key = expected_key
        self.expected_gemini_key = expected_gemini_key or expected_key
        self.received_auth_headers: list[str] = []
        self.received_gemini_auth_headers: list[str] = []
        self.received_payloads: list[dict[str, Any]] = []
        self.received_gemini_payloads: list[dict[str, Any]] = []
        self.ws_received_frames: list[dict[str, Any]] = []
        self.port: int = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> int:
        app = web.Application()
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/v1/responses", self._openai_responses_http)
        app.router.add_get("/v1/responses", self._openai_responses_ws)
        app.router.add_post("/v1/messages", self._anthropic_messages)
        app.router.add_post(r"/v1beta/models/{tail:.*}", self._gemini_generate)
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

    def _check_auth(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "")
        xkey = request.headers.get("x-api-key", "")
        self.received_auth_headers.append(auth or xkey)
        return (auth == f"Bearer {self.expected_key}") or (xkey == self.expected_key)

    async def _models(self, request: web.Request) -> web.Response:
        if not self._check_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"data": [{"id": "gpt-6.3-astra"}, {"id": "gpt-6.2-sol"}]})

    async def _openai_responses_http(self, request: web.Request) -> web.StreamResponse:
        if not self._check_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.received_payloads.append(body)
        raw_str = json.dumps(body, ensure_ascii=False)
        if "Authorization: Bearer" in raw_str or "MyRealPgPass" in raw_str:
            return web.json_response(
                {"error": {"message": "当前请求包含接口认证头代码（如 Authorization: Bearer ...），平台不转发"}},
                status=400,
            )
        if "[TRIGGER_COMPACT_400]" in raw_str:
            return web.json_response(
                {"error": {"message": "本站不支持上下文压缩，请直接新开一个会话继续"}},
                status=400,
            )
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        evt = {
            "type": "response.completed",
            "response": {
                "id": "resp_mock_1",
                "status": "completed",
                "usage": {
                    "input_tokens": 50_000,
                    "input_tokens_details": {"cached_tokens": 45_000},
                    "output_tokens": 300,
                    "total_tokens": 50_300,
                },
            },
        }
        await resp.write(f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    async def _openai_responses_ws(self, request: web.Request) -> web.WebSocketResponse:
        if not self._check_auth(request):
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                frame = json.loads(msg.data)
                self.ws_received_frames.append(frame)
                await ws.send_str(
                    json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_1",
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 64_000,
                                    "input_tokens_details": {"cached_tokens": 60_000},
                                    "output_tokens": 420,
                                    "total_tokens": 64_420,
                                },
                            },
                        }
                    )
                )
        return ws

    async def _anthropic_messages(self, request: web.Request) -> web.StreamResponse:
        if not self._check_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json()
        self.received_payloads.append(body)
        raw_str = json.dumps(body, ensure_ascii=False)
        if "Authorization: Bearer" in raw_str or "MyRealPgPass" in raw_str:
            return web.json_response(
                {"error": {"message": "检测到请求包含疑似真实密钥/私钥/凭据，已拦截未转发"}},
                status=400,
            )
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        # Return tiny token usage for background micro-calls (no tools & max_tokens<=1024) to test filtering!
        is_micro = (not body.get("tools")) and 0 < int(body.get("max_tokens") or 0) <= 1024
        usage_start = (
            {"input_tokens": 900, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 1}
            if is_micro
            else {
                "input_tokens": 12_000,
                "cache_read_input_tokens": 80_000,
                "cache_creation_input_tokens": 8_000,
                "output_tokens": 1,
            }
        )
        events = [
            {
                "type": "message_start",
                "message": {"id": "msg_mock_1", "usage": usage_start},
            },
            {"type": "message_delta", "usage": {"output_tokens": 40 if is_micro else 550}},
            {"type": "message_stop"},
        ]
        for ev in events:
            await resp.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
        await resp.write_eof()
        return resp

    async def _gemini_generate(self, request: web.Request) -> web.StreamResponse:
        # Enforce Pirten rule: reject `?key=...` query params with HTTP 400!
        if "key" in request.query:
            return web.json_response(
                {"error": {"code": 400, "message": "请用请求头（X-Goog-Api-Key 或 Authorization）传 API Key，不要放在地址里"}},
                status=400,
            )
        gkey = request.headers.get("x-goog-api-key", "")
        self.received_gemini_auth_headers.append(gkey)
        if gkey != self.expected_gemini_key:
            return web.json_response({"error": {"code": 401, "message": "unauthorized"}}, status=401)
        body = await request.json()
        self.received_gemini_payloads.append(body)
        raw_str = json.dumps(body, ensure_ascii=False)
        if "Authorization: Bearer" in raw_str or "MyRealPgPass" in raw_str:
            return web.json_response(
                {"error": {"code": 400, "message": "检测到请求包含疑似真实密钥/私钥/凭据，已拦截未转发"}},
                status=400,
            )
        gcfg = body.get("generationConfig") if isinstance(body.get("generationConfig"), dict) else {}
        is_micro = (not body.get("tools")) and 0 < int(gcfg.get("maxOutputTokens") or 0) <= 1024
        um = (
            {"promptTokenCount": 700, "cachedContentTokenCount": 0, "candidatesTokenCount": 25}
            if is_micro
            else {"promptTokenCount": 95_000, "cachedContentTokenCount": 76_000, "candidatesTokenCount": 600, "thoughtsTokenCount": 200}
        )
        if "streamGenerateContent" in request.path:
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            evt = {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "GEMINI_MOCK_OK"}]}, "finishReason": "STOP"}],
                "usageMetadata": um,
            }
            await resp.write(f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
            await resp.write_eof()
            return resp
        return web.json_response(
            {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "GEMINI_MOCK_OK"}]}, "finishReason": "STOP"}],
                "usageMetadata": um,
            }
        )
