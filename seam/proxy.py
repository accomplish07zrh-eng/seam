"""Transparent local loopback HTTP/SSE + WebSocket proxy for Codex, Claude Code & Gemini CLI.

Capabilities:
1. 100% isolated per-engine upstream auth injection: child CLI processes only hold `SEAM_PROXY_MANAGED`;
   the proxy swaps in the matching real upstream API key solely in memory when forwarding upstream
   (never putting keys in URL query params, which Pirten rejects with HTTP 400).
2. Live last-millisecond code-safe DLP scrubbing on outbound OpenAI Responses (`/v1/responses`,
   HTTP POST & WebSocket), Anthropic Messages (`/v1/messages`), and Gemini GenerateContent
   (`/v1beta/models/...:streamGenerateContent` / `:generateContent`) payloads.
3. Optional invisible Gemini `systemInstruction` append for lossless rollover handoff packets & pinned goals
   without modifying Gemini CLI's official core system prompt.
4. Unified tri-engine telemetry: parses real `usage` / `usageMetadata`, filters out lightweight background
   helper micro-calls so they never corrupt context watermarks or `api_calls`, strictly parses WS JSON
   `type == "response.create"`, and catches HTTP 4xx/5xx Pirten DLP / no-compact / limit errors immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import re
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp import WSMsgType, web

from .anthropic_bridge import (
    ResponsesToAnthropicStreamTranslator,
    anthropic_to_responses_request,
    responses_json_to_anthropic_message,
)
from .chat_bridge import ChatReply, chat_chunks, chat_request
from .isolation import SeamCredentials
from .metrics import (
    compute_anthropic_context_tokens,
    compute_gemini_context_tokens,
    compute_openai_context_tokens,
    detect_upstream_limit_reason,
)
from .redact import redact_api_payload, redact_text

TelemetryCallback = Callable[["ProxyTelemetrySnapshot"], None]
ErrorCallback = Callable[[int, str, str | None], None]
RedactCallback = Callable[[list[str]], None]
ModelObservedCallback = Callable[[str | None, str | None], None]

_GEMINI_MODEL_PATH_RE = re.compile(r"/models/([^/:?]+)(?::|$)", re.IGNORECASE)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_MESSAGES_UNSUPPORTED_RE = re.compile(
    r"不支持\s*/v1/messages|改用\s*/v1/responses|/v1/messages.*(?:not supported|disabled|unsupported)",
    re.IGNORECASE,
)


def _decode_json_unicode(text: str) -> str:
    if not text or "\\u" not in text:
        return text
    try:
        return json.dumps(json.loads(text), ensure_ascii=False)
    except Exception:
        return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)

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
    child_calls: int = 0
    child_input_tokens: int = 0
    child_output_tokens: int = 0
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
    observed_thread_id: str | None = None
    observed_thread_ids: list[str] = field(default_factory=list)
    ws_connected: bool = False
    retry_after: float = 0
    last_status_code: int = 0
    retrying: bool = False
    stream_error: bool = False
    consecutive_errors: int = 0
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
            "child_calls": self.child_calls,
            "child_input_tokens": self.child_input_tokens,
            "child_output_tokens": self.child_output_tokens,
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
            "observed_thread_id": self.observed_thread_id,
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
        self.reserve_request = None
        self.record_tokens = None
        self.creds = creds
        self.engine: str | None = None  # Shared CLI launcher routes by protocol until a pane is selected.
        self.dlp_guard = dlp_guard
        self.on_telemetry = on_telemetry
        self.on_upstream_error = on_upstream_error
        self.on_redact = on_redact
        self.on_model_observed = on_model_observed

        self.telemetry = ProxyTelemetrySnapshot()
        self.port: int = 0
        self._child_path = ""
        self._gemini_system_append: str = ""
        self._use_responses_bridge: bool = False
        self._bridge_session_id: str = str(uuid.uuid4())
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._client: aiohttp.ClientSession | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set_gemini_system_append(self, text: str | None) -> None:
        """Set invisible systemInstruction appendix injected on outbound Gemini calls (empty clears)."""
        self._gemini_system_append = (text or "").strip()

    @staticmethod
    def _is_gemini_path(path: str) -> bool:
        p = (path or "").lower()
        return (
            "/v1beta" in p
            or ":generatecontent" in p
            or ":streamgeneratecontent" in p
            or "/models/" in p
        )

    def _is_helper_micro_call(self, payload: dict[str, Any], path: str) -> bool:
        """Detect lightweight background helper calls (title/summary/classifier) that must not pollute watermarks."""
        if not isinstance(payload, dict):
            return False
        p = (path or "").lower()
        is_anthropic = "/messages" in p or ("messages" in payload and "input" not in payload and "contents" not in payload)
        if is_anthropic:
            has_tools = bool(payload.get("tools"))
            max_tok = int(payload.get("max_tokens") or 0)
            req_model = str(payload.get("model") or "").strip()
            if not has_tools and 0 < max_tok <= 1024:
                return True
            if (
                not has_tools
                and req_model
                and req_model == self.creds.claude_small_model
                and self.creds.claude_small_model != self.creds.claude_model
            ):
                return True
        is_gemini = SeamLoopbackProxy._is_gemini_path(p) or ("contents" in payload and "input" not in payload)
        if is_gemini:
            has_tools = bool(payload.get("tools"))
            gcfg = payload.get("generationConfig") if isinstance(payload.get("generationConfig"), dict) else {}
            max_tok = int(gcfg.get("maxOutputTokens") or 0)
            if not has_tools and 0 < max_tok <= 1024:
                return True
        is_responses = "/responses" in p or ("input" in payload and "messages" not in payload and "contents" not in payload)
        if is_responses and not payload.get("tools"):
            inp = payload.get("input")
            if isinstance(inp, list) and inp:
                for item in reversed(inp):
                    if not isinstance(item, dict) or item.get("role") != "user":
                        continue
                    content = item.get("content")
                    txt = ""
                    if isinstance(content, str):
                        txt = content
                    elif isinstance(content, list):
                        txt = " ".join(
                            str(b.get("text") or "")
                            for b in content
                            if isinstance(b, dict) and b.get("text")
                        )
                    if txt.lstrip().lower().startswith("generate a concise, single-line task title"):
                        return True
                    break
        return False

    def reset_part_telemetry(self) -> None:
        """Reset per-Part counters cleanly when rolling over to Part N+1 (preserving observed model/effort!)."""
        ws = self.telemetry.ws_connected
        am = self.telemetry.active_model
        ae = self.telemetry.active_effort
        self._bridge_session_id = str(uuid.uuid4())
        self.telemetry = ProxyTelemetrySnapshot(
            ws_connected=ws,
            active_model=am,
            active_effort=ae,
            observed_thread_id=None,
            last_activity_ts=time.time(),
        )
        self._emit_telemetry()

    def _observe_thread_identity(self, payload: dict[str, Any] | None = None, headers: Any = None) -> None:
        """Sniff Codex's own thread UUID from exclusive proxy headers (`session_id`) or `prompt_cache_key`."""
        candidates: list[str] = []
        if headers is not None:
            for hk in ("session_id", "x-codex-conversation-id", "x-session-id"):
                hv = headers.get(hk)
                if hv:
                    candidates.append(str(hv))
        if isinstance(payload, dict):
            pck = payload.get("prompt_cache_key")
            if isinstance(pck, str) and pck:
                candidates.append(pck)
        # A single CLI process can report transient thread IDs before its main session.
        seen = self.telemetry.observed_thread_ids
        previous = len(seen)
        for cand in candidates:
            m = _UUID_RE.search(cand)
            if m and (tid := m.group(0).lower()) not in seen:
                seen.append(tid)
        if len(seen) != previous:
            self.telemetry.observed_thread_id = seen[0]
            self._emit_telemetry()

    def _observe_request_model_and_effort(self, payload: dict[str, Any], path: str = "") -> None:
        """Sniff live model & reasoning effort from main inference requests (ignoring tiny background helper calls)."""
        if not isinstance(payload, dict) or self._is_helper_micro_call(payload, path):
            return

        model = payload.get("model")
        model_str = str(model).strip() if isinstance(model, str) and model.strip() else None
        if not model_str and self._is_gemini_path(path):
            m = _GEMINI_MODEL_PATH_RE.search(path)
            if m:
                model_str = m.group(1).strip()

        effort_str: str | None = None
        reasoning = payload.get("reasoning")
        if isinstance(reasoning, dict) and reasoning.get("effort"):
            effort_str = str(reasoning["effort"]).strip()
        out_cfg = payload.get("output_config")
        if not effort_str and isinstance(out_cfg, dict) and out_cfg.get("effort"):
            effort_str = str(out_cfg["effort"]).strip()
        if not effort_str and self._is_gemini_path(path):
            gcfg = payload.get("generationConfig")
            if isinstance(gcfg, dict):
                tcfg = gcfg.get("thinkingConfig")
                if isinstance(tcfg, dict) and tcfg.get("thinkingLevel"):
                    effort_str = str(tcfg["thinkingLevel"]).strip().lower()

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

    def _begin_inference(self) -> None:
        t = self.telemetry
        t.in_flight += 1
        t.last_activity_ts = time.time()
        # Only a subsequent request qualifies. The failing request may still be draining.
        t.retrying = t.last_status_code >= 400 and not t.last_limit_reason and t.last_status_code not in (401, 403)
        self._emit_telemetry()

    def _record_usage(self, *, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
        if self.record_tokens:
            self.record_tokens(max(0, input_tokens), max(0, output_tokens))
        self.telemetry.api_calls += 1
        self.telemetry.last_input_tokens = max(0, input_tokens)
        self.telemetry.last_cached_tokens = max(0, cached_tokens)
        self.telemetry.total_input_tokens += max(0, input_tokens)
        self.telemetry.total_cached_tokens += max(0, cached_tokens)
        self.telemetry.total_output_tokens += max(0, output_tokens)
        self._record_success()

    def _record_success(self) -> None:
        self.telemetry.last_status_code = 200
        self.telemetry.retrying = self.telemetry.stream_error = False
        self.telemetry.consecutive_errors = 0
        self.telemetry.retry_after = 0
        self.telemetry.last_error = None
        self.telemetry.last_limit_reason = None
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

    def _http_status(self, response):
        from email.utils import parsedate_to_datetime
        self.telemetry.last_status_code = response.status
        self.telemetry.retry_after = 0
        if response.status in (429,503):
            delay = response.headers.get("Retry-After","")
            try:
                self.telemetry.retry_after = time.time()+int(delay) if delay.isdigit() else parsedate_to_datetime(delay).timestamp()
            except (ValueError, TypeError, OverflowError):
                pass

    def _record_error(self, status_code: int, body_text: str, *, stream=False) -> None:
        safe_txt = body_text
        for secret_key in self.creds.all_secret_keys():
            safe_txt = safe_txt.replace(secret_key, "[REDACTED:seam_upstream_key]")
        safe_txt = redact_text(safe_txt)
        limit_reason = detect_upstream_limit_reason(safe_txt)
        self.telemetry.last_status_code = status_code
        self.telemetry.retrying = False
        self.telemetry.stream_error = stream
        self.telemetry.consecutive_errors += 1
        if stream:
            self.telemetry.retry_after = 0
        self.telemetry.last_error = safe_txt[:600]
        self.telemetry.last_limit_reason = limit_reason
        self.telemetry.last_activity_ts = time.time()
        self._emit_telemetry()
        if self.on_upstream_error:
            try:
                self.on_upstream_error(status_code, safe_txt[:1200], limit_reason)
            except Exception:
                pass

    def _request_engine(self, path: str) -> str:
        path = path.lower()
        if "/messages" in path:
            engine = "claude"
        elif "/responses" in path:
            engine = "codex"
        elif self._is_gemini_path(path):
            engine = "gemini"
        else:
            return self.engine or "codex"
        if self.engine and engine != self.engine:
            raise web.HTTPForbidden(text="当前终端不能使用其他引擎的连接")
        return engine

    def _upstream_target_url(self, request: web.Request) -> str:
        engine = self._request_engine(request.path)
        is_gemini = engine == "gemini"
        raw_base, _ = self.creds.connection(engine)
        base = raw_base.rstrip("/") + "/"
        rel = request.raw_path.lstrip("/")
        target = base + rel
        # Never forward `?key=...` query param on Gemini routes (Pirten explicitly requires header auth!)
        if is_gemini:
            if "pirten.com" in base.lower() and self.creds.gemini_model:
                # Pirten Gemini group only serves configured gemini_model (e.g. gemini-4-neon-high);
                # rewrite any internal flash/flash-lite probe path so it never triggers unsupported-model HTTP 400!
                m_mod = _GEMINI_MODEL_PATH_RE.search(target)
                if m_mod:
                    req_m = m_mod.group(1)
                    if req_m.lower() != self.creds.gemini_model.lower() and "flash" in req_m.lower():
                        target = target[: m_mod.start(1)] + self.creds.gemini_model + target[m_mod.end(1) :]
            if "?" in target:
                sp = urlsplit(target)
                q_items = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True) if k.lower() != "key"]
                target = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q_items), sp.fragment))
        return target

    def _build_upstream_headers(self, request: web.Request, *, is_ws: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        has_auth = False
        has_x_api = False
        has_x_goog = False
        engine = self._request_engine(request.path)
        is_gemini = engine == "gemini"
        _, real_key = self.creds.connection(engine)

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
            if kl == "x-goog-api-key":
                has_x_goog = True
                headers[k] = real_key if real_key else v
                continue
            if kl == "authorization":
                has_auth = True
                headers[k] = f"Bearer {real_key}" if real_key else v
                continue
            if kl == "x-api-key":
                has_x_api = True
                headers[k] = real_key if real_key else v
                continue
            headers[k] = v

        if real_key:
            if is_gemini:
                if not has_x_goog:
                    headers["x-goog-api-key"] = real_key
            else:
                if not has_auth and not has_x_api:
                    headers["Authorization"] = f"Bearer {real_key}"
                elif "/messages" in request.path and not has_x_api:
                    headers["x-api-key"] = real_key
        if not is_ws and "accept-encoding" not in {h.lower() for h in headers}:
            headers["Accept-Encoding"] = "identity"
        return headers

    def _maybe_scrub_json_bytes(
        self, raw_body: bytes, path: str, content_encoding: str = ""
    ) -> tuple[bytes, bool, bool]:
        """Decompress JSON, detect helper micro-calls, sniff model/effort, inject Gemini appendix, and scrub DLP.

        Returns `(body_bytes, stripped_encoding, is_micro_call)`.
        """
        if not raw_body:
            return raw_body, False, False
        is_gemini = self._is_gemini_path(path)
        if not (is_gemini or any(seg in path for seg in ("/responses", "/messages"))):
            return raw_body, False, False
        decoded_bytes = raw_body
        if raw_body[:2] == b"\x1f\x8b":
            try:
                decoded_bytes = gzip.decompress(raw_body)
            except Exception:
                return raw_body, False, False
        elif (content_encoding or "").strip().lower() == "deflate" and not raw_body.lstrip().startswith((b"{", b"[")):
            try:
                decoded_bytes = zlib.decompress(raw_body)
            except Exception:
                try:
                    decoded_bytes = zlib.decompress(raw_body, -zlib.MAX_WBITS)
                except Exception:
                    return raw_body, False, False
        try:
            payload = json.loads(decoded_bytes.decode("utf-8"))
        except Exception:
            return raw_body, False, False
        if not isinstance(payload, dict):
            return raw_body, False, False

        is_micro = self._is_helper_micro_call(payload, path)
        if not is_micro:
            self._observe_request_model_and_effort(payload, path)
            if "/responses" in path.lower():
                self._observe_thread_identity(payload=payload)

        mutated = False
        # Inject invisible Gemini handoff / pinned-goal / hygiene instructions cleanly without touching core system prompt
        if is_gemini and not is_micro and self._gemini_system_append:
            sys_inst = payload.get("systemInstruction")
            if isinstance(sys_inst, dict):
                parts = sys_inst.get("parts")
                if not isinstance(parts, list):
                    parts = []
                    sys_inst["parts"] = parts
                already = any(
                    isinstance(p, dict) and self._gemini_system_append in str(p.get("text") or "")
                    for p in parts
                )
                if not already:
                    parts.append({"text": self._gemini_system_append})
                    mutated = True
            else:
                payload["systemInstruction"] = {"parts": [{"text": self._gemini_system_append}]}
                mutated = True

        if self.dlp_guard:
            cleaned, hits = redact_api_payload(payload)
            if hits:
                self._record_redaction(hits)
                payload = cleaned
                mutated = True

        if not mutated:
            return decoded_bytes, True, is_micro
        out_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return out_bytes, True, is_micro

    def _maybe_scrub_ws_text(self, text: str, headers: Any = None) -> tuple[str, bool]:
        """Scrub outbound WebSocket JSON frame and strictly report whether `payload.type == 'response.create'`."""
        if not text:
            return text, False
        try:
            payload = json.loads(text)
        except Exception:
            return text, False
        if not isinstance(payload, dict):
            return text, False
        is_create = payload.get("type") == "response.create"
        self._observe_request_model_and_effort(payload, "/v1/responses")
        if is_create and not self._is_helper_micro_call(payload, "/v1/responses"):
            self._observe_thread_identity(payload=payload, headers=headers)
        if not self.dlp_guard:
            return text, is_create
        cleaned, hits = redact_api_payload(payload)
        if not hits:
            return text, is_create
        self._record_redaction(hits)
        return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")), is_create

    def _inspect_protocol_event(
        self,
        evt: dict[str, Any],
        anthropic_state: dict[str, int],
        gemini_state: dict[str, int] | None = None,
        *,
        skip_usage: bool = False,
    ) -> None:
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
            if not skip_usage:
                self.telemetry.last_response_has_tool_call = has_tool
                usage = resp_obj.get("usage") if isinstance(resp_obj, dict) else None
                if isinstance(usage, dict):
                    eff_in, cached, out = compute_openai_context_tokens(usage)
                    self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
                else:
                    self._record_success()
            return
        if etype in ("response.failed", "error"):
            if skip_usage:
                return
            self.telemetry.last_response_has_tool_call = False
            err_txt = json.dumps(evt, ensure_ascii=False)
            status = evt.get("status")
            if isinstance(status, int) and 400 <= status <= 599:
                self._record_error(status, err_txt)
            else:
                # A stream failure is not evidence of an HTTP 400 (bad request).
                self._record_error(502, err_txt, stream=True)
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
            if not skip_usage:
                self.telemetry.last_response_has_tool_call = bool(anthropic_state.get("tool_use", 0))
                if anthropic_state.get("in", 0) > 0 or anthropic_state.get("out", 0) > 0:
                    self._record_usage(
                        input_tokens=anthropic_state.get("in", 0),
                        cached_tokens=anthropic_state.get("cached", 0),
                        output_tokens=anthropic_state.get("out", 0),
                    )
                else:
                    self._record_success()
            anthropic_state.clear()
            return

        # Gemini GenerateContent SSE chunks (`candidates` + `usageMetadata`)
        if gemini_state is not None and ("candidates" in evt or "usageMetadata" in evt):
            cands = evt.get("candidates")
            if isinstance(cands, list):
                for c in cands:
                    if not isinstance(c, dict):
                        continue
                    content = c.get("content") if isinstance(c.get("content"), dict) else {}
                    parts = content.get("parts")
                    if isinstance(parts, list):
                        for p in parts:
                            if isinstance(p, dict) and ("functionCall" in p or "function_call" in p):
                                gemini_state["tool_use"] = 1
            um = evt.get("usageMetadata")
            if isinstance(um, dict):
                eff_in, cached, out = compute_gemini_context_tokens(um)
                gemini_state["in"] = max(gemini_state.get("in", 0), eff_in)
                gemini_state["cached"] = max(gemini_state.get("cached", 0), cached)
                gemini_state["out"] = max(gemini_state.get("out", 0), out)
                gemini_state["seen"] = 1
            return

    def _inspect_sse_buffer(
        self,
        buf: str,
        anthropic_state: dict[str, int],
        gemini_state: dict[str, int] | None = None,
        *,
        skip_usage: bool = False,
    ) -> str:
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
                self._inspect_protocol_event(
                    evt, anthropic_state, gemini_state, skip_usage=skip_usage
                )
        return buf

    def new_codex_child_path(self) -> str:
        """A stale config must fail even when Windows reuses a former lane's port."""
        self._child_path = "/seam-child/" + uuid.uuid4().hex
        return self._child_path

    async def _handle_codex_child(self, request: web.Request) -> web.StreamResponse:
        if (self.engine not in (None, "codex") or not self._child_path
                or not request.path.startswith(self._child_path + "/v1/")):
            raise web.HTTPNotFound()
        url = request.rel_url.with_path(request.path[len(self._child_path):]).with_query(request.query)
        # Separate per-connection telemetry prevents child IDs, model changes, errors,
        # and context usage from driving the primary terminal's handoff state machine.
        child = SeamLoopbackProxy(self.creds, dlp_guard=self.dlp_guard, on_redact=self.on_redact)
        child.engine = "codex"
        child._client = self._client
        child.reserve_request = self.reserve_request
        parent = self.telemetry

        def record(input_tokens: int, output_tokens: int) -> None:
            parent.child_calls += 1
            parent.child_input_tokens += input_tokens
            parent.child_output_tokens += output_tokens
            if self.record_tokens:
                self.record_tokens(input_tokens, output_tokens)

        child.record_tokens = record
        return await child._handle_any(request.clone(rel_url=url))

    async def _handle_any(self, request: web.Request) -> web.StreamResponse:
        if request.path.startswith("/seam-child/"):
            return await self._handle_codex_child(request)
        engine = self._request_engine(request.path)
        if not self.creds.connection(engine)[1]:
            raise web.HTTPUnauthorized(text=f"请在 Seam 的 API 设置里配置 {engine} 密钥")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            if getattr(self.creds, engine+"_format") == "chat":
                raise web.HTTPUpgradeRequired(text="Chat Completions 连接请使用 HTTP")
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
        pending_requests = 0
        try:
            async with self._client.ws_connect(
                ws_url, headers=headers, protocols=protocols or (), max_msg_size=64 * 1024 * 1024
            ) as upstream_ws:
                self.telemetry.ws_connected = True
                self.telemetry.last_activity_ts = time.time()
                self._emit_telemetry()

                async def _client_to_upstream() -> None:
                    nonlocal pending_requests
                    async for msg in client_ws:
                        if msg.type == WSMsgType.TEXT:
                            out_txt, is_create = self._maybe_scrub_ws_text(msg.data, request.headers)
                            if is_create:
                                if self.reserve_request and (reason := self.reserve_request()):
                                    await client_ws.send_json(dict(type="error", error=dict(code="budget_exhausted", message=reason)))
                                    continue
                                pending_requests += 1
                                self._begin_inference()
                            await upstream_ws.send_str(out_txt)
                        elif msg.type == WSMsgType.BINARY:
                            if self.reserve_request:
                                await client_ws.close(code=1003, message=b"Budgeted sessions require JSON text frames")
                                return
                            await upstream_ws.send_bytes(msg.data)
                        elif msg.type == WSMsgType.CLOSE:
                            await upstream_ws.close()
                            break

                async def _upstream_to_client() -> None:
                    nonlocal pending_requests
                    last_stream_ts = 0.0
                    async for msg in upstream_ws:
                        if msg.type == WSMsgType.TEXT:
                            now_s = time.time()
                            if now_s - last_stream_ts >= 1.0:
                                last_stream_ts = now_s
                                self.telemetry.last_activity_ts = now_s
                            try:
                                evt = json.loads(msg.data)
                                if isinstance(evt, dict):
                                    etype = str(evt.get("type") or "")
                                    try:
                                        self._inspect_protocol_event(evt, anthropic_state)
                                    finally:
                                        # Publish completion only after the final tool flag and usage are known.
                                        if pending_requests and etype in ("response.completed", "response.done", "response.failed", "error"):
                                            pending_requests -= 1
                                            self.telemetry.in_flight = max(0, self.telemetry.in_flight - 1)
                                            self._emit_telemetry()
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
                if pending_requests and t2 in done and t1 not in done and not client_ws.closed:
                    self._record_error(502, "Upstream closed before completion", stream=True)
        except Exception as exc:
            self._record_error(502, f"WebSocket upstream error: {exc}", stream=True)
            if not client_ws.closed:
                await client_ws.close(code=1011, message=b"upstream error")
        finally:
            self.telemetry.ws_connected = False
            # A reconnect may already have a new request on another socket.
            self.telemetry.in_flight = max(0, self.telemetry.in_flight - pending_requests)
            self._emit_telemetry()
        return client_ws

    def _should_preemptively_bridge_anthropic(self, payload: dict[str, Any] | None) -> bool:
        if self.creds.claude_format != "auto":
            return self.creds.claude_format == "responses"
        if self._use_responses_bridge:
            return True
        if not isinstance(payload, dict):
            return False
        up = self.creds.effective_claude_upstream().lower()
        model = str(payload.get("model") or "").strip().lower()
        # Pirten currently serves gpt-* models exclusively via /v1/responses; bridge proactively on first call!
        return ("pirten.com" in up) and model.startswith("gpt-")

    async def _handle_anthropic_via_responses(
        self,
        request: web.Request,
        anth_payload: dict[str, Any],
        *,
        is_micro: bool,
    ) -> web.StreamResponse:
        """Translate Claude Code `/v1/messages` request & SSE stream seamlessly via upstream `/v1/responses`."""
        assert self._client is not None
        req_model = str(anth_payload.get("model") or self.creds.claude_model or "gpt-6.3-astra").strip()
        # Avoid sending unsupported small model alias on Pirten responses-only gateway
        if "pirten.com" in self.creds.effective_claude_upstream().lower() and req_model == "gpt-6.2-sol":
            req_model = self.creds.claude_model or "gpt-6.3-astra"
            anth_payload = {**anth_payload, "model": req_model}

        bridge_session_key = f"seam_cc_{self._bridge_session_id}"
        resp_payload = anthropic_to_responses_request(
            anth_payload,
            default_model=self.creds.claude_model or "gpt-6.3-astra",
            default_effort=self.creds.claude_effort or "max",
            session_key=bridge_session_key,
        )
        if self.dlp_guard:
            scrubbed, hits = redact_api_payload(resp_payload)
            if hits:
                self._record_redaction(hits)
                resp_payload = scrubbed

        body_bytes = json.dumps(resp_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        target = urljoin(self.creds.effective_claude_upstream() + "/", "v1/responses")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "Accept": "text/event-stream" if resp_payload.get("stream") else "application/json",
            "session_id": bridge_session_key,
        }
        if self.creds.claude_api_key:
            headers["Authorization"] = f"Bearer {self.creds.claude_api_key}"
        ua = request.headers.get("User-Agent")
        if ua:
            headers["User-Agent"] = ua

        async with self._client.request(
            "POST",
            target,
            headers=headers,
            data=body_bytes,
            allow_redirects=False,
        ) as upstream:
            if not is_micro:
                self._http_status(upstream)
            if upstream.status >= 400:
                err_bytes = await upstream.read()
                err_text = err_bytes.decode("utf-8", errors="replace")
                if not is_micro:
                    self._record_error(upstream.status, err_text)
                err_msg = err_text
                try:
                    ej = json.loads(err_text)
                    if isinstance(ej, dict) and isinstance(ej.get("error"), dict) and ej["error"].get("message"):
                        err_msg = str(ej["error"]["message"])
                except Exception:
                    pass
                return web.json_response(
                    {"type": "error", "error": {"type": "invalid_request_error", "message": err_msg}},
                    status=upstream.status,
                )

            ctype = upstream.headers.get("Content-Type", "").lower()
            if "text/event-stream" in ctype or resp_payload.get("stream"):
                stream_resp = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "Cache-Control": "no-cache",
                    },
                )
                await stream_resp.prepare(request)
                translator = ResponsesToAnthropicStreamTranslator(model=req_model)
                last_stream_ts = 0.0
                async for chunk in upstream.content.iter_any():
                    if not chunk:
                        continue
                    now_s = time.time()
                    if now_s - last_stream_ts >= 1.0:
                        last_stream_ts = now_s
                        self.telemetry.last_activity_ts = now_s
                    out_bytes = translator.feed_bytes(chunk)
                    if out_bytes:
                        await stream_resp.write(out_bytes)
                tail = translator.finish()
                if tail:
                    await stream_resp.write(tail)
                if translator.error_text and not is_micro:
                    self._record_error(502, translator.error_text, stream=True)
                elif not is_micro and translator.saw_usage:
                    self.telemetry.last_response_has_tool_call = translator.has_tool_call
                    self._record_usage(
                        input_tokens=translator.final_input_tokens,
                        cached_tokens=translator.final_cached_tokens,
                        output_tokens=translator.final_output_tokens,
                    )
                await stream_resp.write_eof()
                return stream_resp

            data = await upstream.read()
            try:
                parsed_resp = json.loads(data.decode("utf-8", errors="replace"))
            except Exception:
                return web.Response(status=upstream.status, body=data)
            if not isinstance(parsed_resp, dict):
                return web.Response(status=upstream.status, body=data)
            anth_msg, eff_in, cached, out_tok, saw_tool = responses_json_to_anthropic_message(
                parsed_resp, requested_model=req_model
            )
            if not is_micro and (eff_in > 0 or out_tok > 0):
                self.telemetry.last_response_has_tool_call = saw_tool
                self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out_tok)
            return web.json_response(anth_msg, status=200)

    async def _handle_chat(self, request, engine, raw, is_micro):
        try:
            body = json.loads(raw)
            model = getattr(self.creds, engine+"_model")
            stream = bool(body.get("stream"))
            if engine == "gemini":
                stream = ":streamgeneratecontent" in request.path.lower()
                match = re.search(r"/models/(.+?):(?:stream)?generateContent", request.path, re.I)
                if match:
                    model = match[1]
            payload, custom, namespaces = chat_request(engine, body, model, stream)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            message = "Chat Completions 无法转换此内容或工具，请使用原生格式"
            if not is_micro:
                self._record_error(400, message)
            return web.json_response({"error":{"message":message}}, status=400)
        base, key = self.creds.connection(engine)
        headers = {"Authorization":"Bearer "+key, "Accept-Encoding":"identity",
                   "Accept":"text/event-stream" if stream else "application/json"}
        reply = ChatReply(engine, payload["model"], custom, namespaces)
        downstream = None
        try:
            async with self._client.post(base+"/v1/chat/completions", json=payload, headers=headers,
                                         allow_redirects=False) as upstream:
                if not is_micro:
                    self._http_status(upstream)
                if upstream.status != 200:
                    status = upstream.status if upstream.status >= 400 else 502
                    if not is_micro:
                        self._record_error(status, (await upstream.content.read(8192)).decode(errors="replace"))
                    return web.json_response({"error":{"message":f"Chat Completions 返回 HTTP {upstream.status}"}}, status=status)
                if stream:
                    downstream = web.StreamResponse(headers={"Content-Type":"text/event-stream", "Cache-Control":"no-cache"})
                    await downstream.prepare(request)
                    await downstream.write(reply.event("created", response=reply.response))
                async for chunk in chat_chunks(upstream):
                    self.telemetry.last_activity_ts = time.time()
                    data = reply.feed(chunk)
                    if downstream is not None and data:
                        await downstream.write(data)
                tail = reply.finish()
                if not is_micro:
                    self.telemetry.last_response_has_tool_call = bool(reply.calls)
                    inp, cached, out = compute_openai_context_tokens(reply.response["usage"])
                    self._record_usage(input_tokens=inp, cached_tokens=cached, output_tokens=out)
                if downstream is None:
                    return web.json_response(reply.as_json())
                await downstream.write(tail)
        except (aiohttp.ClientError, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            error = dict(message="Chat Completions 请求中断或响应格式不完整", code="upstream_error")
            if not is_micro:
                self._record_error(502, error["message"])
            if downstream is None:
                return web.json_response(dict(error=error), status=502)
            with contextlib.suppress(ConnectionError):
                await downstream.write(reply.event("failed", response=dict(reply.response, status="failed", error=error)))
        return downstream

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        assert self._client is not None
        target = self._upstream_target_url(request)
        raw_body = await request.read()
        path_l = request.path.lower()
        is_anthropic_messages = request.method.upper() == "POST" and "/messages" in path_l and not path_l.endswith("/count_tokens")
        is_count_tokens = request.method.upper() == "POST" and path_l.endswith("/count_tokens")
        is_gemini_count_tokens = request.method.upper() == "POST" and self._is_gemini_path(path_l) and ":counttokens" in path_l
        is_gemini_gen = self._is_gemini_path(path_l) and (
            ":generatecontent" in path_l or ":streamgeneratecontent" in path_l
        )
        is_inference_path = request.method.upper() == "POST" and (
            is_gemini_gen
            or is_anthropic_messages
            or ("/responses" in path_l)
        )

        # Fast local fallback for `/v1/messages/count_tokens` and Gemini `:countTokens` on Pirten
        engine = self._request_engine(request.path)
        chat = getattr(self.creds, engine+"_format") == "chat"
        if is_count_tokens and (self.creds.claude_format in ("responses","chat") or (
                self.creds.claude_format == "auto" and (self._use_responses_bridge or
                "pirten.com" in self.creds.effective_claude_upstream().lower()))):
            return web.json_response({"input_tokens": max(1, len(raw_body) // 4)}, status=200)
        if is_gemini_count_tokens and (chat or "pirten.com" in self.creds.effective_gemini_upstream().lower()):
            return web.json_response({"totalTokens": max(1, len(raw_body) // 4)}, status=200)

        parsed_anth_payload: dict[str, Any] | None = None
        if raw_body:
            body_to_send, stripped_enc, is_micro = self._maybe_scrub_json_bytes(
                raw_body, request.path, request.headers.get("Content-Encoding", "")
            )
            if is_anthropic_messages and body_to_send:
                try:
                    cand = json.loads(body_to_send.decode("utf-8"))
                    if isinstance(cand, dict):
                        parsed_anth_payload = cand
                except Exception:
                    parsed_anth_payload = None
        else:
            body_to_send, stripped_enc, is_micro = None, False, False

        if is_inference_path and self.reserve_request and (reason := self.reserve_request()):
            return web.json_response({"error": {"code": "budget_exhausted", "message": reason}}, status=402)
        is_inference = is_inference_path and not is_micro
        if is_inference and "/responses" in path_l:
            self._observe_thread_identity(headers=request.headers)
        headers = self._build_upstream_headers(request, is_ws=False)
        if stripped_enc:
            for k in list(headers.keys()):
                if k.lower() == "content-encoding":
                    headers.pop(k, None)

        if is_inference:
            self._begin_inference()

        anthropic_state: dict[str, int] = {}
        gemini_state: dict[str, int] | None = {} if is_gemini_gen else None
        try:
            if chat:
                if not is_inference_path or (engine == "codex" and not path_l.endswith("/responses")):
                    return web.json_response({"error":{"message":"此路由不支持 Chat Completions"}}, status=404)
                return await self._handle_chat(request, engine, body_to_send, is_micro)
            # Direct transparent bridge when upstream is Responses-only (e.g. Pirten gpt-6.3-astra)
            if is_anthropic_messages and parsed_anth_payload is not None and self._should_preemptively_bridge_anthropic(parsed_anth_payload):
                self._use_responses_bridge = True
                return await self._handle_anthropic_via_responses(
                    request, parsed_anth_payload, is_micro=is_micro
                )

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
                if is_inference:
                    self._http_status(upstream)

                if upstream.status >= 400:
                    err_bytes = await upstream.read()
                    err_text = err_bytes.decode("utf-8", errors="replace")
                    err_decoded = _decode_json_unicode(err_text)
                    # Auto-detect Responses-only upstream and seamlessly retry THIS exact request via /v1/responses!
                    if (
                        is_anthropic_messages
                        and self.creds.claude_format == "auto"
                        and parsed_anth_payload is not None
                        and upstream.status in (400, 404, 405)
                        and _MESSAGES_UNSUPPORTED_RE.search(err_decoded)
                    ):
                        if self.reserve_request and (reason := self.reserve_request()):
                            return web.json_response({"error": {"code": "budget_exhausted", "message": reason}}, status=402)
                        self._use_responses_bridge = True
                        return await self._handle_anthropic_via_responses(
                            request, parsed_anth_payload, is_micro=is_micro
                        )
                    if is_inference:
                        self._record_error(upstream.status, err_decoded)
                    return web.Response(status=upstream.status, headers=resp_headers, body=err_bytes)

                ctype = upstream.headers.get("Content-Type", "").lower()
                if "text/event-stream" in ctype:
                    stream_resp = web.StreamResponse(status=upstream.status, headers=resp_headers)
                    await stream_resp.prepare(request)
                    sse_buf = ""
                    last_stream_ts = 0.0
                    async for chunk in upstream.content.iter_any():
                        if not chunk:
                            continue
                        now_s = time.time()
                        if now_s - last_stream_ts >= 1.0:
                            last_stream_ts = now_s
                            self.telemetry.last_activity_ts = now_s
                        sse_buf += chunk.decode("utf-8", errors="replace")
                        sse_buf = self._inspect_sse_buffer(
                            sse_buf, anthropic_state, gemini_state, skip_usage=not is_inference
                        )
                        await stream_resp.write(chunk)
                    if sse_buf:
                        self._inspect_sse_buffer(
                            sse_buf + "\n", anthropic_state, gemini_state, skip_usage=not is_inference
                        )
                    if gemini_state and gemini_state.get("seen") and not is_micro:
                        self.telemetry.last_response_has_tool_call = bool(gemini_state.get("tool_use", 0))
                        self._record_usage(
                            input_tokens=gemini_state.get("in", 0),
                            cached_tokens=gemini_state.get("cached", 0),
                            output_tokens=gemini_state.get("out", 0),
                        )
                    await stream_resp.write_eof()
                    return stream_resp

                data = await upstream.read()
                if is_inference and "application/json" in ctype:
                    try:
                        parsed = json.loads(data.decode("utf-8", errors="replace"))
                        if isinstance(parsed, dict):
                            if is_gemini_gen and isinstance(parsed.get("usageMetadata"), dict):
                                gs: dict[str, int] = {}
                                self._inspect_protocol_event(parsed, anthropic_state, gs, skip_usage=False)
                                self.telemetry.last_response_has_tool_call = bool(gs.get("tool_use", 0))
                                eff_in, cached, out = compute_gemini_context_tokens(parsed["usageMetadata"])
                                self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
                            elif isinstance(parsed.get("usage"), dict):
                                usage = parsed["usage"]
                                if "/messages" in path_l:
                                    eff_in, cached, out = compute_anthropic_context_tokens(usage)
                                else:
                                    eff_in, cached, out = compute_openai_context_tokens(usage)
                                self._record_usage(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
                    except Exception:
                        pass
                return web.Response(status=upstream.status, headers=resp_headers, body=data)
        except Exception as exc:
            if is_inference:
                self._record_error(502, f"HTTP upstream proxy error: {exc}")
            return web.json_response({"error": {"message": f"seam proxy error: {exc}"}}, status=502)
        finally:
            if is_inference:
                self.telemetry.in_flight = max(0, self.telemetry.in_flight - 1)
                self._emit_telemetry()
