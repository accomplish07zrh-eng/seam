"""Transparent Anthropic Messages (`/v1/messages`) <-> OpenAI Responses (`/v1/responses`) protocol bridge.

Allows genuine official Claude Code CLI to run seamlessly against OpenAI Responses-only upstreams
(such as Pirten when `/v1/messages` is disabled in favor of `/v1/responses`), preserving:
- Full multi-turn tool calling (`tool_use` <-> `function_call`, `tool_result` <-> `function_call_output`)
- Live SSE streaming of `thinking_delta`, `text_delta`, and `input_json_delta`
- Effort mapping (`max` / `xhigh` -> `xhigh`, `high`, `medium`, `low`)
- Deterministic `prompt_cache_key` for high upstream prefix cache hit rates
- Exact effective context & cache token reporting back to both Claude Code UI and seam telemetry
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from .metrics import compute_openai_context_tokens

_EFFORT_MAP = {
    "max": "xhigh",
    "xhigh": "xhigh",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "minimal": "low",
}

_UNSUPPORTED_SCHEMA_KEYS = {
    "$schema",
    "cache_control",
    "defer_loading",
    "strict",
    "examples",
}


def _normalize_schema(schema: Any) -> dict[str, Any]:
    """Sanitize Anthropic JSON Schema into clean OpenAI Responses function parameters schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _UNSUPPORTED_SCHEMA_KEYS:
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _normalize_schema(pv) if isinstance(pv, dict) else pv for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = _normalize_schema(v)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[k] = [_normalize_schema(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def _flatten_system_prompt(system_val: Any) -> str:
    if isinstance(system_val, str):
        return system_val.strip()
    if isinstance(system_val, list):
        parts: list[str] = []
        for blk in system_val:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk.strip())
            elif isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                parts.append(str(blk["text"]).strip())
        return "\n\n".join(p for p in parts if p)
    return ""


def _flatten_tool_result_output(content: Any, *, is_error: bool = False) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype == "text" and blk.get("text") is not None:
                    parts.append(str(blk["text"]))
                elif btype == "image":
                    parts.append("[image omitted]")
                else:
                    parts.append(json.dumps(blk, ensure_ascii=False))
        text = "\n".join(parts)
    elif content is None:
        text = ""
    else:
        text = json.dumps(content, ensure_ascii=False)
    if is_error and text and not text.lstrip().lower().startswith("error"):
        text = f"Error: {text}"
    return text or "(empty)"


def _extract_reasoning_effort(payload: dict[str, Any]) -> str | None:
    out_cfg = payload.get("output_config")
    if isinstance(out_cfg, dict) and out_cfg.get("effort"):
        raw = str(out_cfg["effort"]).strip().lower()
        return _EFFORT_MAP.get(raw, "high")
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        raw = str(reasoning["effort"]).strip().lower()
        return _EFFORT_MAP.get(raw, "high")
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        ttype = str(thinking.get("type") or "").lower()
        if ttype == "disabled":
            return None
        budget = int(thinking.get("budget_tokens") or 0)
        if budget >= 24_000:
            return "xhigh"
        if budget >= 8_000:
            return "high"
        if ttype in ("enabled", "adaptive"):
            return "high"
    return None


def anthropic_to_responses_request(
    payload: dict[str, Any],
    *,
    default_model: str = "gpt-6.3-astra",
    default_effort: str = "xhigh",
    session_key: str | None = None,
) -> dict[str, Any]:
    """Convert an Anthropic `/v1/messages` JSON body into an OpenAI `/v1/responses` JSON body."""
    model = str(payload.get("model") or default_model).strip() or default_model
    instructions = _flatten_system_prompt(payload.get("system"))

    input_items: list[dict[str, Any]] = []
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")

        if role == "user":
            if isinstance(content, str):
                input_items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": content}],
                    }
                )
            elif isinstance(content, list):
                pending_parts: list[dict[str, Any]] = []

                def _flush_user() -> None:
                    if pending_parts:
                        input_items.append(
                            {"type": "message", "role": "user", "content": list(pending_parts)}
                        )
                        pending_parts.clear()

                for blk in content:
                    if isinstance(blk, str):
                        pending_parts.append({"type": "input_text", "text": blk})
                        continue
                    if not isinstance(blk, dict):
                        continue
                    btype = str(blk.get("type") or "")
                    if btype == "tool_result":
                        _flush_user()
                        call_id = str(blk.get("tool_use_id") or f"call_{secrets.token_hex(6)}")
                        out_txt = _flatten_tool_result_output(
                            blk.get("content"), is_error=bool(blk.get("is_error"))
                        )
                        input_items.append(
                            {
                                "type": "function_call_output",
                                "call_id": call_id,
                                "output": out_txt,
                            }
                        )
                    elif btype == "text":
                        txt = str(blk.get("text") or "")
                        if txt:
                            pending_parts.append({"type": "input_text", "text": txt})
                    elif btype == "image":
                        src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
                        stype = str(src.get("type") or "")
                        if stype == "base64" and src.get("data"):
                            media = str(src.get("media_type") or "image/png")
                            pending_parts.append(
                                {
                                    "type": "input_image",
                                    "image_url": f"data:{media};base64,{src['data']}",
                                }
                            )
                        elif stype == "url" and src.get("url"):
                            pending_parts.append(
                                {"type": "input_image", "image_url": str(src["url"])}
                            )
                _flush_user()

        elif role == "assistant":
            if isinstance(content, str):
                input_items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": content}],
                    }
                )
            elif isinstance(content, list):
                pending_text: list[dict[str, Any]] = []

                def _flush_asst() -> None:
                    if pending_text:
                        input_items.append(
                            {"type": "message", "role": "assistant", "content": list(pending_text)}
                        )
                        pending_text.clear()

                for blk in content:
                    if isinstance(blk, str):
                        pending_text.append({"type": "output_text", "text": blk})
                        continue
                    if not isinstance(blk, dict):
                        continue
                    btype = str(blk.get("type") or "")
                    if btype in ("thinking", "redacted_thinking"):
                        continue
                    if btype == "text":
                        txt = str(blk.get("text") or "")
                        if txt:
                            pending_text.append({"type": "output_text", "text": txt})
                    elif btype == "tool_use":
                        _flush_asst()
                        call_id = str(blk.get("id") or f"call_{secrets.token_hex(6)}")
                        name = str(blk.get("name") or "tool")
                        inp = blk.get("input")
                        args_str = (
                            inp
                            if isinstance(inp, str)
                            else json.dumps(inp if inp is not None else {}, ensure_ascii=False)
                        )
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": call_id,
                                "name": name,
                                "arguments": args_str,
                            }
                        )
                _flush_asst()

    # Convert Anthropic tool definitions -> OpenAI Responses function tools
    tools_out: list[dict[str, Any]] = []
    tool_names: list[str] = []
    for t in payload.get("tools") or []:
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        schema = t.get("input_schema")
        if name and isinstance(schema, dict):
            tool_names.append(str(name))
            tools_out.append(
                {
                    "type": "function",
                    "name": str(name),
                    "description": str(t.get("description") or ""),
                    "parameters": _normalize_schema(schema),
                }
            )

    req: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "stream": bool(payload.get("stream", False)),
        "store": False,
    }
    if instructions:
        req["instructions"] = instructions
    if tools_out:
        req["tools"] = tools_out
        req["parallel_tool_calls"] = True

    tc = payload.get("tool_choice")
    if isinstance(tc, dict):
        tct = str(tc.get("type") or "").lower()
        if tct == "auto":
            req["tool_choice"] = "auto"
        elif tct == "any":
            req["tool_choice"] = "required"
        elif tct == "none":
            req["tool_choice"] = "none"
        elif tct == "tool" and tc.get("name"):
            req["tool_choice"] = {"type": "function", "name": str(tc["name"])}

    if payload.get("max_tokens"):
        try:
            max_tok = int(payload["max_tokens"])
            if max_tok > 0:
                req["max_output_tokens"] = max_tok
        except (TypeError, ValueError):
            pass

    effort = _extract_reasoning_effort(payload)
    if effort is None and tools_out:
        effort = _EFFORT_MAP.get(default_effort.lower(), "xhigh")
    if effort:
        req["reasoning"] = {"effort": effort, "summary": "auto"}

    # Immutable per-Part prompt_cache_key: NEVER hash mutable `tools` or `instructions`,
    # otherwise Claude `ToolSearch` or system-prompt refreshes mutate the key mid-session
    # and split the live recording on upstream gateways (like Pirten)!
    if session_key:
        req["prompt_cache_key"] = session_key
    else:
        meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        uid = str(meta.get("user_id") or "")
        seed = f"{model}|{uid}"
        cache_hash = hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:24]
        req["prompt_cache_key"] = f"seam_cc_{cache_hash}"
    return req


def _sse_chunk(event_name: str, data_obj: dict[str, Any]) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n".encode("utf-8")


def _to_anthropic_usage(usage: dict[str, Any]) -> tuple[dict[str, int], int, int, int]:
    eff_in, cached, out = compute_openai_context_tokens(usage)
    non_cached = max(0, eff_in - cached)
    anth = {
        "input_tokens": non_cached,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
        "output_tokens": out,
    }
    return anth, eff_in, cached, out


class ResponsesToAnthropicStreamTranslator:
    """Incremental translator from OpenAI `/v1/responses` SSE events to Anthropic `/v1/messages` SSE bytes."""

    def __init__(self, *, model: str) -> None:
        self.model = model
        self.msg_id = f"msg_{secrets.token_hex(12)}"
        self._started = False
        self._finished = False
        self._next_block_index = 0
        self._open_block_index: int | None = None
        self._open_block_kind: str | None = None  # "thinking" | "text" | "tool_use"
        self._tool_blocks: dict[str, dict[str, Any]] = {}  # item_id/call_id -> state
        self._saw_tool_use = False
        self._saw_text = False
        self._sse_buf = ""

        # Final telemetry extracted from response.completed
        self.final_input_tokens = 0
        self.final_cached_tokens = 0
        self.final_output_tokens = 0
        self.has_tool_call = False
        self.saw_usage = False
        self.error_text: str | None = None

    def _ensure_started(self) -> list[bytes]:
        if self._started:
            return []
        self._started = True
        return [
            _sse_chunk(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": self.msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": self.model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "output_tokens": 0,
                        },
                    },
                },
            )
        ]

    def _close_open_block(self) -> list[bytes]:
        if self._open_block_index is None:
            return []
        idx = self._open_block_index
        self._open_block_index = None
        self._open_block_kind = None
        return [_sse_chunk("content_block_stop", {"type": "content_block_stop", "index": idx})]

    def _ensure_block(self, kind: str) -> list[bytes]:
        out = self._ensure_started()
        if self._open_block_kind == kind and self._open_block_index is not None:
            return out
        out.extend(self._close_open_block())
        idx = self._next_block_index
        self._next_block_index += 1
        self._open_block_index = idx
        self._open_block_kind = kind
        if kind == "thinking":
            cb = {"type": "thinking", "thinking": ""}
        else:
            cb = {"type": "text", "text": ""}
        out.append(_sse_chunk("content_block_start", {"type": "content_block_start", "index": idx, "content_block": cb}))
        return out

    def _open_tool_block(self, item_key: str, call_id: str, name: str) -> tuple[dict[str, Any], list[bytes]]:
        existing = self._tool_blocks.get(item_key)
        if existing is not None:
            return existing, []
        out = self._ensure_started()
        out.extend(self._close_open_block())
        idx = self._next_block_index
        self._next_block_index += 1
        self._open_block_index = idx
        self._open_block_kind = "tool_use"
        self._saw_tool_use = True
        self.has_tool_call = True
        info = {"index": idx, "call_id": call_id, "name": name, "streamed": False, "closed": False}
        self._tool_blocks[item_key] = info
        if call_id and call_id != item_key:
            self._tool_blocks[call_id] = info
        out.append(
            _sse_chunk(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
                },
            )
        )
        return info, out

    def feed_bytes(self, chunk: bytes) -> bytes:
        self._sse_buf += chunk.decode("utf-8", errors="replace")
        out_chunks: list[bytes] = []
        while "\n" in self._sse_buf:
            line, self._sse_buf = self._sse_buf.split("\n", 1)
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
                out_chunks.extend(self._handle_event(evt))
        return b"".join(out_chunks)

    def finish(self) -> bytes:
        out: list[bytes] = []
        if self._sse_buf.strip():
            out.append(self.feed_bytes(b"\n"))
        if not self._finished:
            out.extend(self._emit_final_stop(status="completed", usage={}))
        return b"".join(out)

    def _emit_final_stop(self, *, status: str, usage: dict[str, Any]) -> list[bytes]:
        if self._finished:
            return []
        self._finished = True
        out = self._ensure_started()
        out.extend(self._close_open_block())
        anth_usage, eff_in, cached, out_tok = _to_anthropic_usage(usage)
        if eff_in > 0 or out_tok > 0:
            self.final_input_tokens = eff_in
            self.final_cached_tokens = cached
            self.final_output_tokens = out_tok
            self.saw_usage = True
        stop_reason = (
            "tool_use"
            if self._saw_tool_use
            else ("max_tokens" if status == "incomplete" else "end_turn")
        )
        out.append(
            _sse_chunk(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": anth_usage,
                },
            )
        )
        out.append(_sse_chunk("message_stop", {"type": "message_stop"}))
        return out

    def _handle_event(self, evt: dict[str, Any]) -> list[bytes]:
        etype = str(evt.get("type") or "")
        out: list[bytes] = []

        if etype == "response.created":
            resp = evt.get("response") if isinstance(evt.get("response"), dict) else {}
            if resp.get("id"):
                self.msg_id = f"msg_{resp['id']}"
            if resp.get("model"):
                self.model = str(resp["model"])
            out.extend(self._ensure_started())
            return out

        if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            delta = str(evt.get("delta") or "")
            if delta:
                out.extend(self._ensure_block("thinking"))
                out.append(
                    _sse_chunk(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": self._open_block_index,
                            "delta": {"type": "thinking_delta", "thinking": delta},
                        },
                    )
                )
            return out

        if etype in ("response.reasoning_summary_text.done", "response.reasoning_text.done"):
            if self._open_block_kind == "thinking":
                out.extend(self._close_open_block())
            return out

        if etype == "response.output_text.delta":
            delta = str(evt.get("delta") or "")
            if delta:
                self._saw_text = True
                out.extend(self._ensure_block("text"))
                out.append(
                    _sse_chunk(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": self._open_block_index,
                            "delta": {"type": "text_delta", "text": delta},
                        },
                    )
                )
            return out

        if etype == "response.output_text.done":
            if self._open_block_kind == "text":
                out.extend(self._close_open_block())
            return out

        if etype == "response.output_item.added":
            item = evt.get("item") if isinstance(evt.get("item"), dict) else {}
            if item.get("type") == "function_call":
                item_id = str(item.get("id") or item.get("call_id") or f"fc_{self._next_block_index}")
                call_id = str(item.get("call_id") or item_id)
                name = str(item.get("name") or "tool")
                _, chunks = self._open_tool_block(item_id, call_id, name)
                out.extend(chunks)
            return out

        if etype == "response.function_call_arguments.delta":
            delta = str(evt.get("delta") or "")
            item_id = str(evt.get("item_id") or evt.get("call_id") or "")
            info = self._tool_blocks.get(item_id)
            if info is None:
                info, chunks = self._open_tool_block(
                    item_id or f"fc_{self._next_block_index}",
                    item_id or f"call_{secrets.token_hex(6)}",
                    str(evt.get("name") or "tool"),
                )
                out.extend(chunks)
            if delta:
                info["streamed"] = True
                out.append(
                    _sse_chunk(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": info["index"],
                            "delta": {"type": "input_json_delta", "partial_json": delta},
                        },
                    )
                )
            return out

        if etype == "response.output_item.done":
            item = evt.get("item") if isinstance(evt.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "function_call":
                item_id = str(item.get("id") or item.get("call_id") or "")
                call_id = str(item.get("call_id") or item_id or f"call_{secrets.token_hex(6)}")
                name = str(item.get("name") or "tool")
                info, chunks = self._open_tool_block(item_id or call_id, call_id, name)
                out.extend(chunks)
                if not info["streamed"]:
                    args_str = str(item.get("arguments") or "{}")
                    info["streamed"] = True
                    out.append(
                        _sse_chunk(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": info["index"],
                                "delta": {"type": "input_json_delta", "partial_json": args_str},
                            },
                        )
                    )
                if not info["closed"]:
                    info["closed"] = True
                    if self._open_block_index == info["index"]:
                        out.extend(self._close_open_block())
            elif itype == "message" and not self._saw_text:
                for c in item.get("content") or []:
                    if isinstance(c, dict) and c.get("text"):
                        self._saw_text = True
                        out.extend(self._ensure_block("text"))
                        out.append(
                            _sse_chunk(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": self._open_block_index,
                                    "delta": {"type": "text_delta", "text": str(c["text"])},
                                },
                            )
                        )
                if self._open_block_kind == "text":
                    out.extend(self._close_open_block())
            return out

        if etype in ("response.completed", "response.done"):
            resp = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            # Emit non-streamed fallback outputs if upstream sent only response.completed
            for item in resp.get("output") or []:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                if itype == "function_call":
                    item_id = str(item.get("id") or item.get("call_id") or "")
                    call_id = str(item.get("call_id") or item_id or f"call_{secrets.token_hex(6)}")
                    if item_id not in self._tool_blocks and call_id not in self._tool_blocks:
                        info, chunks = self._open_tool_block(item_id or call_id, call_id, str(item.get("name") or "tool"))
                        out.extend(chunks)
                        out.append(
                            _sse_chunk(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": info["index"],
                                    "delta": {"type": "input_json_delta", "partial_json": str(item.get("arguments") or "{}")},
                                },
                            )
                        )
                        info["streamed"] = True
                        info["closed"] = True
                        out.extend(self._close_open_block())
                elif itype == "message" and not self._saw_text:
                    for c in item.get("content") or []:
                        if isinstance(c, dict) and c.get("text"):
                            self._saw_text = True
                            out.extend(self._ensure_block("text"))
                            out.append(
                                _sse_chunk(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": self._open_block_index,
                                        "delta": {"type": "text_delta", "text": str(c["text"])},
                                    },
                                )
                            )
                    if self._open_block_kind == "text":
                        out.extend(self._close_open_block())

            usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
            out.extend(self._emit_final_stop(status=str(resp.get("status") or "completed"), usage=usage))
            return out

        if etype in ("response.failed", "error"):
            err = evt.get("error") or (evt.get("response") or {}).get("error") or evt
            self.error_text = json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err)
            out.append(
                _sse_chunk(
                    "error",
                    {"type": "error", "error": {"type": "api_error", "message": self.error_text[:600]}},
                )
            )
            self._finished = True
            return out

        return out


def responses_json_to_anthropic_message(
    resp_obj: dict[str, Any], *, requested_model: str
) -> tuple[dict[str, Any], int, int, int, bool]:
    """Convert non-streaming OpenAI `/v1/responses` JSON into an Anthropic Message JSON object."""
    content_blocks: list[dict[str, Any]] = []
    saw_tool = False
    for item in resp_obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "")
        if itype == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("text"):
                    content_blocks.append({"type": "text", "text": str(c["text"])})
        elif itype == "function_call":
            saw_tool = True
            raw_args = item.get("arguments")
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except Exception:
                parsed_args = {}
            content_blocks.append(
                {
                    "type": "tool_use",
                    "id": str(item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}"),
                    "name": str(item.get("name") or "tool"),
                    "input": parsed_args if isinstance(parsed_args, dict) else {},
                }
            )
    if not content_blocks and resp_obj.get("output_text"):
        content_blocks.append({"type": "text", "text": str(resp_obj["output_text"])})

    usage = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
    anth_usage, eff_in, cached, out_tok = _to_anthropic_usage(usage)
    status = str(resp_obj.get("status") or "completed")
    stop_reason = "tool_use" if saw_tool else ("max_tokens" if status == "incomplete" else "end_turn")
    msg = {
        "id": f"msg_{resp_obj.get('id') or secrets.token_hex(10)}",
        "type": "message",
        "role": "assistant",
        "model": str(resp_obj.get("model") or requested_model),
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": anth_usage,
    }
    return msg, eff_in, cached, out_tok, saw_tool
