"""Transparent local loopback HTTP/SSE + WebSocket proxy for Codex & Claude Code.

Capabilities:
1. 100% isolated upstream auth injection: child CLI processes only hold `SEAM_PROXY_MANAGED`;
   the proxy swaps in the real upstream API key solely in memory when forwarding to upstream.
2. Live last-millisecond code-safe DLP scrubbing on outbound OpenAI Responses (`/v1/responses`,
   both HTTP POST and WebSocket frames) and Anthropic Messages (`/v1/messages`) payloads —
   local dev/DB/auth tests run completely real while secrets & auth-header literals are scrubbed
   right before hitting the upstream gateway.
3. Unified dual-engine telemetry: parses real `usage` from OpenAI SSE/WS (`response.completed`)
   and Anthropic SSE (`message_start` + `message_delta`), tracks in-flight status, and catches
   HTTP 4xx/5xx Pirten DLP / no-compact / limit errors immediately.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin

import aiohttp
from aiohttp import WSMsgType, web

from .isolation import PROXY_PLACEHOLDER_TOKEN, SeamCredentials
from .metrics import (
    compute_anthropic_context_tokens,
    compute_openai_context_tokens,
    detect_upstream_limit_reason,
)
from .redact import redact_api_payload, redact_text

TelemetryCallback = Callable[["ProxyTelemetrySnapshot"], None]
ErrorCallback = Callable[[int, str, str | None], None]
RedactCallback = Callable[[list[str]], None]
ModelObservedCallback = Callable[[str | None, str | None], None]

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


@dataclass
class ProxyTelemetrySnapshot:
    api_calls: int = 0
    last_input_tokens: int = 0
    last_cached_tokens: int = 0
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    redacted_requests: int = 0
    redacted_hits_total: int = 0
    recent_redacted_rules: list[str] = field(default_factory=list)
    in_flight: int = 0
    last_response_has_tool_call: bool = False
    active_model: str | None = None
    active_effort: str | None = None
    ws_connected: bool = False
    last_status_code: int = 0
    last_error: str | None = None
    last_limit_reason: str | None = None
    last_activity_ts: float = 0.0

    @property
    def cache_hit_rate(self) -> float | None:
        if self.total_input_tokens <= 0:
            return None
        return min(1.0, max(0.0, self.total_cached_tokens / self.total_input_tokens))

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_calls": self.api_calls,
            "last_input_tokens": self.last_input_tokens,
            "last_cached_tokens": self.last_cached_tokens,
            "total_input_tokens": self.total_input_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_output_tokens": self.total_output_tokens,
            "cache_hit_rate": self.cache_hit_rate,
            "redacted_requests": self.redacted_requests,
            "redacted_hits_total": self.redacted_hits_total,
            "recent_redacted_rules": list(self.recent_redacted_rules),
            "in_flight": self.in_flight,
            "last_response_has_tool_call": self.last_response_has_tool_call,
            "active_model": self.active_model,
            "active_effort": self.active_effort,
            "ws_connected": self.ws_connected,
            "last_status_code": self.last_status_code,
            "last_error": self.last_error,
            "last_limit_reason": self.last_limit_reason,
            "last_activity_ts": self.last_activity_ts,
        }


class SeamLoopbackProxy:
    """Async loopback reverse proxy supporting HTTP/SSE + WebSocket for both Codex and Claude Code."""

    def __init__(
        self,
        creds: SeamCredentials,
        *,
        dlp_guard: bool = True,
        on_telemetry: TelemetryCallback | None = None,
        on_upstream_error: ErrorCallback | None = None,
        on_redact: RedactCallback | None = None,
        on_model_observed: ModelObservedCallback | None = None,
    ) -> None:
        self.creds = creds
        self.dlp_guard = dlp_guard
        self.on_telemetry = on_telemetry
        self.on_upstream_error = on_upstream_error
        self.on_redact = on_redact
        self.on_model_observed = on_model_observed

        self.telemetry = ProxyTelemetrySnapshot()
        self.port: int = 0
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._client: aiohttp.ClientSession | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def reset_part_telemetry(self) -> None:
        """Reset per-Part counters cleanly when rolling over to Part N+1 (preserving observed model/effort!)."""
        ws = self.telemetry.ws_connected
        am = self.telemetry.active_model
        ae = self.telemetry.active_effort
        self.telemetry = ProxyTelemetrySnapshot(
            ws_connected=ws,
            active_model=am,
            active_effort=ae,
            last_activity_ts=time.time(),
        )
        self._emit_telemetry()

    def _observe_request_model_and_effort(self, payload: dict[str, Any], path: str = "") -> None:
        """Sniff live model & reasoning effort from main inference requests (ignoring tiny background helper calls)."""
        if not isinstance(payload, dict):
            return
        # Skip Claude Code lightweight helper micro-calls (title/haiku summaries without tools and tiny max_tokens)
        is_anthropic = "/messages" in path or ("messages" in payload and "input" not in payload)
        if is_anthropic:
            has_tools = bool(payload.get("tools"))
            max_tok = int(payload.get("max_tokens") or 0)
            if not has_tools and 0 < max_tok <= 1024:
                return

        model = payload.get("model")
        model_str = str(model).strip() if isinstance(model, str) and model.strip() else None
        effort_str: str | None = None
        reasoning = payload.get("reasoning")
        if isinstance(reasoning, dict) and reasoning.get("effort"):
            effort_str = str(reasoning["effort"]).strip()
        out_cfg = payload.get("output_config")
        if not effort_str and isinstance(out_cfg, dict) and out_cfg.get("effort"):
            effort_str = str(out_cfg["effort"]).strip()

        changed = False
        if model_str and model_str != self.telemetry.active_model:
            self.telemetry.active_model = model_str
            changed = True
        if effort_str and effort_str != self.telemetry.active_effort:
            self.telemetry.active_effort = effort_str
            changed = True
        if changed:
            self._emit_telemetry()
            if self.on_model_observed:
                try:
                    self.on_model_observed(self.telemetry.active_model, self.telemetry.active_effort)
                except Exception:
                    pass

    def set_dlp_guard(self, enabled: bool) -> None:
        self.dlp_guard = bool(enabled)

    async def start(self) -> int:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)
        connector = aiohttp.TCPConnector(limit=64, ssl=True)
        self._client = aiohttp.ClientSession(timeout=timeout, connector=connector, auto_decompress=False)

        self._app = web.Application(client_max_size=64 * 1024 * 1024)
        self._app.router.add_route("*", "/{tail:.*}", self._handle_any)
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="127.0.0.1", port=0)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else []
        self.port = int(sockets[0].getsockname()[1]) if sockets else 0
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._client is not None:
            await self._client.close()
            self._client = None

    def _emit_telemetry(self) -> None:
        if self.on_telemetry:
            try:
                self.on_telemetry(self.telemetry)
            except Exception:
                pass

    def _record_usage(self, *, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
        self.telemetry.api_calls += 1
        self.telemetry.last_input_tokens = max(0, input_tokens)
        self.telemetry.last_cached_tokens = max(0, cached_tokens)
        self.telemetry.total_input_tokens += max(0, input_tokens)
        self.telemetry.total_cached_tokens += max(0, cached_tokens)
        self.telemetry.total_output_tokens += max(0, output_tokens)
        self.telemetry.last_activity_ts = time.time()
        self._emit_telemetry()

    def _record_redaction(self, hits: list[str]) -> None:
        if not hits:
            return
        self.telemetry.redacted_requests += 1
        self.telemetry.redacted_hits_total += len(hits)
        for h in hits:
            if h not in self.telemetry.recent_redacted_rules:
                self.telemetry.recent_redacted_rules.append(h)
        self.telemetry.recent_redacted_rules = self.telemetry.recent_redacted_rules[-8:]
        self.telemetry.last_activity_ts = time.time()
        self._emit_telemetry()
        if self.on_redact:
            try:
                self.on_redact(hits)
            except Exception:
                pass

    def _record_error(self, status_code: int, body_text: str) -> None:
        safe_txt = body_text
        if self.creds.api_key:
            safe_txt = safe_txt.replace(self.creds.api_key, "[REDACTED:seam_upstream_key]")
        safe_txt = redact_text(safe_txt)
        limit_reason = detect_upstream_limit_reason(safe_txt)
        self.telemetry.last_status_code = status_code
        self.telemetry.last_error = safe_txt[:600]
        self.telemetry.last_limit_reason = limit_reason
        self.telemetry.last_activity_ts = time.time()
        self._emit_telemetry()
        if self.on_upstream_error:
            try:
                self.on_upstream_error(status_code, safe_txt[:1200], limit_reason)
            except Exception:
                pass

    def _upstream_target_url(self, request: web.Request) -> str:
        base = self.creds.upstream_url.rstrip("/") + "/"
        rel = request.raw_path.lstrip("/")
        return urljoin(base, rel)

    def _build_upstream_headers(self, request: web.Request, *, is_ws: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        has_auth = False
        has_x_api = False
        real_key = self.creds.api_key

        for k, v in request.headers.items():
            kl = k.lower()
            if kl in _HOP_BY_HOP or kl == "content-encoding":
                continue
            if is_ws and kl.startswith("sec-websocket-"):
                continue
            if kl == "accept-encoding" and not is_ws:
                # Request uncompressed SSE/JSON so streaming telemetry parsing never needs gzip decoding
                headers[k] = "identity"
                continue
            if kl == "authorization":
                has_auth = True
                if real_key and (PROXY_PLACEHOLDER_TOKEN in v or not v.strip()):
                    headers[k] = f"Bearer {real_key}"
                elif real_key:
                    headers[k] = f"Bearer {real_key}"
                else:
                    headers[k] = v
                continue
            if kl == "x-api-key":
                has_x_api = True
                if real_key:
                    headers[k] = real_key
                else:
                    headers[k] = v
                continue
            headers[k] = v

        if real_key:
            if not has_auth and not has_x_api:
                headers["Authorization"] = f"Bearer {real_key}"
            elif "/messages" in request.path and not has_x_api:
                headers["x-api-key"] = real_key
        if not is_ws and "accept-encoding" not in {h.lower() for h in headers}:
            headers["Accept-Encoding"] = "identity"
        return headers

    def _maybe_scrub_json_bytes(
        self, raw_body: bytes, path: str, content_encoding: str = ""
    ) -> tuple[bytes, bool]:
        """Handle both aiohttp-decoded and raw gzip/deflate JSON bodies, sniff model/effort, and scrub outbound secrets."""
        if not raw_body:
            return raw_body, False
        if not any(seg in path for seg in ("/responses", "/messages")):
            return raw_body, False
        decoded_bytes = raw_body
        if raw_body[:2] == b"\x1f\x8b":
            try:
                decoded_bytes = gzip.decompress(raw_body)
            except Exception:
                return raw_body, False
        elif (content_encoding or "").strip().lower() == "deflate" and not raw_body.lstrip().startswith((b"{", b"[")):
            try:
                decoded_bytes = zlib.decompress(raw_body)
            except Exception:
                try:
                    decoded_bytes = zlib.decompress(raw_body, -zlib.MAX_WBITS)
                except Exception:
                    return raw_body, False
        try:
            payload = json.loads(decoded_bytes.decode("utf-8"))
        except Exception:
            return raw_body, False
        if not isinstance(payload, dict):
            return raw_body, False
        self._observe_request_model_and_effort(payload, path)
        if not self.dlp_guard:
            return decoded_bytes, True
        cleaned, hits = redact_api_payload(payload)
        if not hits:
            return decoded_bytes, True
        self._record_redaction(hits)
        scrubbed_bytes = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return scrubbed_bytes, True

    def _maybe_scrub_ws_text(self, text: str) -> str:
        if not text:
            return text
        try:
            payload = json.loads(text)
        except Exception:
            return text
        if not isinstance(payload, dict):
            return text
        self._observe_request_model_and_effort(payload, "/v1/responses")
        if not self.dlp_guard:
            return text
        cleaned, hits = redact_api_payload(payload)
        if not hits:
            return text
        self._record_redaction(hits)
        return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))

    def _inspect_protocol_event(self, evt: dict[str, Any], anthropic_state: dict[str, int]) -> None:
        etype = str(evt.get("type") or "")
        # OpenAI / Codex Responses SSE or WS completion
        if etype in ("response.completed", "response.done"):
            resp_obj = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            outputs = resp_obj.get("output") if isinstance(resp_obj, dict) else None
            has_tool = False
            if isinstance(outputs, list):
                has_tool = any(
                    isinstance(o, dict) and str(o.get("type") or "") in ("function_call", "custom_tool_call", "local_shell_call")
                    for o in outputs
                )
            self.telemetry.last_response_has_tool_call = has_tool
            usage = resp_obj.get("usage") if isinstance(resp_obj, dict) else None
            if isinstance(usage, dict):
                eff_in, cached, out = compute_openai_context_tokens(usage)
                self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
            return
        if etype in ("response.failed", "error"):
            self.telemetry.last_response_has_tool_call = False
            err_txt = json.dumps(evt, ensure_ascii=False)
            self._record_error(400, err_txt)
            return

        # Anthropic Messages SSE events (`message_start` -> `message_delta` -> `message_stop`)
        if etype == "message_start":
            msg = evt.get("message") if isinstance(evt.get("message"), dict) else {}
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if isinstance(usage, dict):
                eff_in, cached, out = compute_anthropic_context_tokens(usage)
                anthropic_state["in"] = eff_in
                anthropic_state["cached"] = cached
                anthropic_state["out"] = out
            anthropic_state["tool_use"] = 0
            return
        if etype == "message_delta":
            delta = evt.get("delta") if isinstance(evt.get("delta"), dict) else {}
            if delta.get("stop_reason") == "tool_use":
                anthropic_state["tool_use"] = 1
            usage = evt.get("usage")
            if isinstance(usage, dict):
                anthropic_state["out"] = max(
                    anthropic_state.get("out", 0), int(usage.get("output_tokens") or 0)
                )
            return
        if etype == "message_stop":
            self.telemetry.last_response_has_tool_call = bool(anthropic_state.get("tool_use", 0))
            if anthropic_state.get("in", 0) > 0 or anthropic_state.get("out", 0) > 0:
                self._record_usage(
                    input_tokens=anthropic_state.get("in", 0),
                    cached_tokens=anthropic_state.get("cached", 0),
                    output_tokens=anthropic_state.get("out", 0),
                )
                anthropic_state.clear()
            return

    def _inspect_sse_buffer(self, buf: str, anthropic_state: dict[str, int]) -> str:
        """Consume complete SSE lines from `buf`, returning leftover partial line."""
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload_str = s[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                evt = json.loads(payload_str)
            except Exception:
                continue
            if isinstance(evt, dict):
                self._inspect_protocol_event(evt, anthropic_state)
        return buf

    async def _handle_any(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._handle_websocket(request)
        return await self._handle_http(request)

    async def _handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        assert self._client is not None
        target = self._upstream_target_url(request)
        if target.startswith("https://"):
            ws_url = "wss://" + target[len("https://") :]
        elif target.startswith("http://"):
            ws_url = "ws://" + target[len("http://") :]
        else:
            ws_url = target

        protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        client_ws = web.WebSocketResponse(protocols=protocols or (), max_msg_size=64 * 1024 * 1024)
        await client_ws.prepare(request)

        headers = self._build_upstream_headers(request, is_ws=True)
        anthropic_state: dict[str, int] = {}
        try:
            async with self._client.ws_connect(
                ws_url, headers=headers, protocols=protocols or (), max_msg_size=64 * 1024 * 1024
            ) as upstream_ws:
                self.telemetry.ws_connected = True
                self.telemetry.last_activity_ts = time.time()
                self._emit_telemetry()

                async def _client_to_upstream() -> None:
                    async for msg in client_ws:
                        if msg.type == WSMsgType.TEXT:
                            out_txt = self._maybe_scrub_ws_text(msg.data)
                            if '"response.create"' in out_txt:
                                self.telemetry.in_flight += 1
                                self._emit_telemetry()
                            await upstream_ws.send_str(out_txt)
                        elif msg.type == WSMsgType.BINARY:
                            await upstream_ws.send_bytes(msg.data)
                        elif msg.type == WSMsgType.CLOSE:
                            await upstream_ws.close()
                            break

                async def _upstream_to_client() -> None:
                    async for msg in upstream_ws:
                        if msg.type == WSMsgType.TEXT:
                            try:
                                evt = json.loads(msg.data)
                                if isinstance(evt, dict):
                                    etype = str(evt.get("type") or "")
                                    if etype in ("response.completed", "response.done", "response.failed", "error"):
                                        self.telemetry.in_flight = max(0, self.telemetry.in_flight - 1)
                                    self._inspect_protocol_event(evt, anthropic_state)
                            except Exception:
                                pass
                            await client_ws.send_str(msg.data)
                        elif msg.type == WSMsgType.BINARY:
                            await client_ws.send_bytes(msg.data)
                        elif msg.type == WSMsgType.CLOSE:
                            await client_ws.close()
                            break

                t1 = asyncio.create_task(_client_to_upstream())
                t2 = asyncio.create_task(_upstream_to_client())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                for d in done:
                    try:
                        d.result()
                    except asyncio.CancelledError:
                        pass
        except Exception as exc:
            self._record_error(502, f"WebSocket upstream error: {exc}")
            if not client_ws.closed:
                await client_ws.close(code=1011, message=b"upstream error")
        finally:
            self.telemetry.ws_connected = False
            self.telemetry.in_flight = 0
            self._emit_telemetry()
        return client_ws

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        assert self._client is not None
        target = self._upstream_target_url(request)
        raw_body = await request.read()
        is_inference = request.method.upper() == "POST" and any(
            seg in request.path for seg in ("/responses", "/messages")
        ) and not request.path.endswith("/count_tokens")

        if raw_body:
            body_to_send, stripped_enc = self._maybe_scrub_json_bytes(
                raw_body, request.path, request.headers.get("Content-Encoding", "")
            )
        else:
            body_to_send, stripped_enc = None, False
        headers = self._build_upstream_headers(request, is_ws=False)
        if stripped_enc:
            for k in list(headers.keys()):
                if k.lower() == "content-encoding":
                    headers.pop(k, None)

        if is_inference:
            self.telemetry.in_flight += 1
            self.telemetry.last_activity_ts = time.time()
            self._emit_telemetry()

        anthropic_state: dict[str, int] = {}
        try:
            async with self._client.request(
                request.method,
                target,
                headers=headers,
                data=body_to_send,
                allow_redirects=False,
            ) as upstream:
                resp_headers = {
                    k: v
                    for k, v in upstream.headers.items()
                    if k.lower() not in _HOP_BY_HOP
                }
                self.telemetry.last_status_code = upstream.status

                if upstream.status >= 400:
                    err_bytes = await upstream.read()
                    err_text = err_bytes.decode("utf-8", errors="replace")
                    self._record_error(upstream.status, err_text)
                    return web.Response(status=upstream.status, headers=resp_headers, body=err_bytes)

                ctype = upstream.headers.get("Content-Type", "").lower()
                if "text/event-stream" in ctype:
                    stream_resp = web.StreamResponse(status=upstream.status, headers=resp_headers)
                    await stream_resp.prepare(request)
                    sse_buf = ""
                    async for chunk in upstream.content.iter_any():
                        if not chunk:
                            continue
                        sse_buf += chunk.decode("utf-8", errors="replace")
                        sse_buf = self._inspect_sse_buffer(sse_buf, anthropic_state)
                        await stream_resp.write(chunk)
                    if sse_buf:
                        self._inspect_sse_buffer(sse_buf + "\n", anthropic_state)
                    await stream_resp.write_eof()
                    return stream_resp

                data = await upstream.read()
                if is_inference and "application/json" in ctype:
                    try:
                        parsed = json.loads(data.decode("utf-8", errors="replace"))
                        if isinstance(parsed, dict) and isinstance(parsed.get("usage"), dict):
                            usage = parsed["usage"]
                            if "/messages" in request.path:
                                eff_in, cached, out = compute_anthropic_context_tokens(usage)
                            else:
                                eff_in, cached, out = compute_openai_context_tokens(usage)
                            self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
                    except Exception:
                        pass
                return web.Response(status=upstream.status, headers=resp_headers, body=data)
        except Exception as exc:
            self._record_error(502, f"HTTP upstream proxy error: {exc}")
            return web.json_response({"error": {"message": f"seam proxy error: {exc}"}}, status=502)
        finally:
            if is_inference:
                self.telemetry.in_flight = max(0, self.telemetry.in_flight - 1)
                self._emit_telemetry()
