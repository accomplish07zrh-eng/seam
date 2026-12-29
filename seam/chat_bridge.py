"""Translate native CLI requests to a Chat Completions endpoint and back."""

from __future__ import annotations

import json
import uuid
from collections import defaultdict, deque

from .anthropic_bridge import (
    ResponsesToAnthropicStreamTranslator,
    anthropic_to_responses_request,
    responses_json_to_anthropic_message,
)


def _id(prefix):
    return prefix + "_" + uuid.uuid4().hex


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _content(value):
    if isinstance(value, str):
        return value
    parts = []
    for block in value:
        if block["type"] in ("input_text", "output_text", "text"):
            parts.append(dict(type="text", text=block["text"]))
        elif block["type"] == "input_image" and block.get("image_url"):
            parts.append(dict(type="image_url", image_url={"url": block["image_url"]}))
        else:
            raise ValueError("不支持的消息内容")
    if all(p["type"] == "text" for p in parts):
        return "\n".join(p["text"] for p in parts)
    return parts


def _gemini_input(body, model, stream):
    items, tools = [], []
    pending = defaultdict(deque)
    system = body.get("systemInstruction") or {}
    for msg in ([dict(system, role="system")] if system else []) + body["contents"]:
        role = "assistant" if msg.get("role") == "model" else msg.get("role", "user")
        for part in msg["parts"]:
            if part.get("thought"):
                continue
            if "text" in part:
                items.append(dict(role=role, content=part["text"]))
            elif "inlineData" in part and part["inlineData"]["mimeType"].startswith("image/"):
                image = part["inlineData"]
                url = "data:" + image["mimeType"] + ";base64," + image["data"]
                items.append(dict(role=role, content=[dict(type="input_image", image_url=url)]))
            elif "functionCall" in part:
                call = part["functionCall"]
                cid = call.get("id") or _id("call")
                pending[call["name"]].append(cid)
                items.append(
                    dict(
                        type="function_call",
                        name=call["name"],
                        call_id=cid,
                        arguments=_json(call.get("args", {})),
                    )
                )
            elif "functionResponse" in part:
                result = part["functionResponse"]
                queue = pending[result["name"]]
                cid = result.get("id") or queue[0]
                queue.remove(cid)
                items.append(dict(type="function_call_output", call_id=cid, output=_json(result["response"])))
            else:
                raise ValueError("不支持的 Gemini 内容")
    for group in body.get("tools", []):
        for tool in group["functionDeclarations"]:
            schema = tool.get("parametersJsonSchema", tool.get("parameters", {"type": "object"}))
            tools.append(
                dict(
                    type="function",
                    name=tool["name"],
                    description=tool.get("description", ""),
                    parameters=_schema(schema),
                )
            )
    req = dict(model=model, input=items, tools=tools, stream=stream)
    config = body.get("generationConfig", {})
    for key, dest in (
        ("temperature", "temperature"),
        ("topP", "top_p"),
        ("maxOutputTokens", "max_output_tokens"),
        ("stopSequences", "stop"),
    ):
        if key in config:
            req[dest] = config[key]
    if config.get("responseMimeType") == "application/json":
        schema = config.get("responseJsonSchema") or config.get("responseSchema")
        req["response_format"] = (
            dict(type="json_schema", json_schema=dict(name="output", schema=_schema(schema)))
            if schema
            else dict(type="json_object")
        )
    mode = body.get("toolConfig", {}).get("functionCallingConfig", {})
    if mode.get("mode") in ("ANY", "NONE"):
        req["tool_choice"] = "required" if mode["mode"] == "ANY" else "none"
        if mode.get("allowedFunctionNames"):
            req["tools"] = [t for t in tools if t["name"] in mode["allowedFunctionNames"]]
    return req


def _schema(node):
    if isinstance(node, list):
        return [_schema(v) for v in node]
    if isinstance(node, dict):
        return {k: v.lower() if k == "type" and isinstance(v, str) else _schema(v) for k, v in node.items()}
    return node


def chat_request(engine, body, model, stream):
    if engine == "claude":
        if any("input_schema" not in t for t in body.get("tools", [])):
            raise ValueError("不支持托管工具")
        for msg in body["messages"]:
            if isinstance(msg["content"], list) and any(
                isinstance(b, dict)
                and b.get("type")
                not in ("text", "image", "thinking", "redacted_thinking", "tool_use", "tool_result")
                for b in msg["content"]
            ):
                raise ValueError("不支持的 Claude 内容")
        req = anthropic_to_responses_request(body, default_model=model)
        for k in ("temperature", "top_p"):
            if k in body:
                req[k] = body[k]
        if "stop_sequences" in body:
            req["stop"] = body["stop_sequences"]
    elif engine == "gemini":
        req = _gemini_input(body, model, stream)
    else:
        req = body
    if req.get("previous_response_id"):
        raise ValueError("需要完整上下文")
    messages, tools, custom, namespaces = [], [], set(), {}

    def wire_name(namespace, name):
        return namespace + "__" + name if namespace else name

    def flatten(source):
        for tool in source:
            if tool["type"] == "namespace":
                for child in tool["tools"]:
                    wire = wire_name(tool["name"], child["name"])
                    namespaces[wire] = (tool["name"], child["name"])
                    yield dict(child, name=wire)
            else:
                yield tool

    if req.get("instructions"):
        messages.append(dict(role="system", content=req["instructions"]))
    inputs = req["input"]
    if isinstance(inputs, str):
        inputs = [dict(role="user", content=inputs)]
    for item in inputs:
        kind = item.get("type", "message")
        if kind == "message":
            role = item["role"]
            messages.append(
                dict(role="system" if role == "developer" else role, content=_content(item["content"]))
            )
        elif kind in ("function_call", "custom_tool_call"):
            if not messages or messages[-1]["role"] != "assistant":
                messages.append(dict(role="assistant", content=None))
            args = item["arguments"] if kind == "function_call" else _json({"input": item["input"]})
            messages[-1].setdefault("tool_calls", []).append(
                dict(
                    id=item["call_id"],
                    type="function",
                    function=dict(name=wire_name(item.get("namespace"), item["name"]), arguments=args),
                )
            )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            messages.append(dict(role="tool", tool_call_id=item["call_id"], content=_content(item["output"])))
        elif kind != "reasoning":
            raise ValueError("不支持的 Responses 条目")
    for tool in flatten(req.get("tools") or []):
        kind = tool["type"]
        if kind == "custom":
            custom.add(tool["name"])
            tool = dict(
                tool,
                parameters=dict(type="object", properties={"input": {"type": "string"}}, required=["input"]),
            )
        elif kind != "function":
            raise ValueError("不支持托管工具")
        tools.append(
            dict(
                type="function",
                function={
                    k: tool[k]
                    for k in ("name", "description", "parameters", "strict")
                    if tool.get(k) is not None
                },
            )
        )
    out = dict(model=req.get("model") or model, messages=messages, stream=stream)
    if stream:
        out["stream_options"] = {"include_usage": True}
    if tools:
        out["tools"] = tools
        choice = req.get("tool_choice", "auto")
        out["tool_choice"] = (
            dict(type="function", function=dict(name=choice["name"])) if isinstance(choice, dict) else choice
        )
        if "parallel_tool_calls" in req:
            out["parallel_tool_calls"] = req["parallel_tool_calls"]
    if req.get("max_output_tokens"):
        out["max_tokens"] = req["max_output_tokens"]
    for key in ("temperature", "top_p", "stop", "response_format"):
        if key in req:
            out[key] = req[key]
    fmt = (req.get("text") or {}).get("format") or {}
    if fmt.get("type") == "json_schema":
        out["response_format"] = dict(
            type="json_schema", json_schema={k: v for k, v in fmt.items() if k != "type"}
        )
    elif fmt.get("type") == "json_object":
        out["response_format"] = fmt
    return out, custom, namespaces


class ChatReply:
    """Forward text immediately. Assemble interleaved tool arguments by index before dispatch."""

    def __init__(self, engine, model, custom, namespaces):
        self.namespaces = namespaces
        self.engine, self.custom = engine, custom
        self.response = dict(id=_id("resp"), object="response", model=model, status="in_progress", output=[])
        self.translator = ResponsesToAnthropicStreamTranslator(model=model) if engine == "claude" else None
        self.msg = dict(id=_id("msg"), type="message", role="assistant", content=[], status="in_progress")
        self.calls = {}
        self.text = []
        self.usage = {}
        self.reason = None
        self.seq = 0

    def event(self, kind, **fields):
        if self.engine == "gemini":
            if kind == "output_text.delta":
                return self.google([dict(text=fields["delta"])])
            if kind == "completed":
                return self.google(self.google_tools(), final=True)
            if kind == "failed":
                return self.google([], error=fields["response"]["error"])
            return b""
        name = "response." + kind
        data = _json(dict(type=name, sequence_number=self.seq, **fields))
        self.seq += 1
        packet = f"event: {name}\ndata: {data}\n\n".encode()
        return self.translator.feed_bytes(packet) if self.translator else packet

    def google_tools(self):
        return [
            dict(functionCall=dict(id=item["call_id"], name=item["name"], args=json.loads(item["arguments"])))
            for item in self.response["output"]
            if item["type"] == "function_call"
        ]

    def google(self, parts, final=False, error=None, stream=True):
        candidate = dict(index=0, content=dict(role="model", parts=parts))
        obj = dict(candidates=[candidate], modelVersion=self.response["model"])
        if final:
            candidate["finishReason"] = "MAX_TOKENS" if self.reason == "length" else "STOP"
            u = self.response["usage"]
            obj["usageMetadata"] = dict(
                promptTokenCount=u["input_tokens"],
                candidatesTokenCount=u["output_tokens"],
                totalTokenCount=u["total_tokens"],
            )
        if error:
            obj = dict(error=error)
        return ("data: " + _json(obj) + "\n\n").encode() if stream else obj

    def feed(self, chunk):
        if chunk.get("error"):
            raise ValueError("上游流错误")
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        if not chunk.get("choices"):
            return b""
        choice = chunk["choices"][0]
        self.reason = choice.get("finish_reason") or self.reason
        delta = choice.get("delta") or choice.get("message") or {}
        for i, part in enumerate(delta.get("tool_calls") or []):
            call = self.calls.setdefault(part.get("index", i), dict(id="", name="", arguments=""))
            call["id"] = part.get("id") or call["id"]
            for key in ("name", "arguments"):
                call[key] += (part.get("function") or {}).get(key) or ""
        text = delta.get("content") or delta.get("refusal")
        if not text:
            return b""
        packet = b""
        if not self.text:
            packet += self.event("output_item.added", output_index=0, item=self.msg)
            packet += self.event(
                "content_part.added",
                output_index=0,
                item_id=self.msg["id"],
                content_index=0,
                part=dict(type="output_text", text="", annotations=[]),
            )
        self.text.append(text)
        return packet + self.event(
            "output_text.delta", output_index=0, item_id=self.msg["id"], content_index=0, delta=text
        )

    def finish(self):
        if self.reason not in ("stop", "length", "tool_calls") or not (self.text or self.calls):
            raise ValueError("上游未正常结束")
        if self.calls and self.reason == "length":
            raise ValueError("工具参数不完整")
        packet = b""
        items = self.response["output"]
        if self.text:
            text = "".join(self.text)
            part = dict(type="output_text", text=text, annotations=[])
            self.msg.update(content=[part], status="completed")
            items.append(self.msg)
            packet += self.event(
                "output_text.done", output_index=0, item_id=self.msg["id"], content_index=0, text=text
            )
            packet += self.event(
                "content_part.done", output_index=0, item_id=self.msg["id"], content_index=0, part=part
            )
            packet += self.event("output_item.done", output_index=0, item=self.msg)
        for index in sorted(self.calls):
            call = self.calls[index]
            name, args = call["name"], call["arguments"] or "{}"
            if not name or not isinstance(json.loads(args), dict):
                raise ValueError("无效工具调用")
            custom = name in self.custom
            kind = "custom_tool_call" if custom else "function_call"
            field = "input" if custom else "arguments"
            value = json.loads(args)["input"] if custom else args
            item = dict(
                id=_id("fc"), type=kind, name=name, call_id=call["id"] or _id("call"), status="in_progress"
            )
            if name in self.namespaces:
                item["namespace"], item["name"] = self.namespaces[name]
            item[field] = ""
            pos = len(items)
            packet += self.event("output_item.added", output_index=pos, item=item)
            packet += self.event(
                kind + "_" + field + ".delta", output_index=pos, item_id=item["id"], delta=value
            )
            packet += self.event(
                kind + "_" + field + ".done", output_index=pos, item_id=item["id"], **{field: value}
            )
            item[field] = value
            item["status"] = "completed"
            packet += self.event("output_item.done", output_index=pos, item=item)
            items.append(item)
        u = self.usage
        inp, out = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        usage = dict(
            input_tokens=inp,
            output_tokens=out,
            total_tokens=int(u.get("total_tokens") or inp + out),
            input_tokens_details=u.get("prompt_tokens_details") or {"cached_tokens": 0},
            output_tokens_details=u.get("completion_tokens_details") or {"reasoning_tokens": 0},
        )
        self.response.update(status="completed", usage=usage)
        if self.reason == "length":
            self.response.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        event = "incomplete" if self.reason == "length" and self.engine == "codex" else "completed"
        return packet + self.event(event, response=self.response)

    def as_json(self):
        if self.engine == "claude":
            return responses_json_to_anthropic_message(self.response, requested_model=self.response["model"])[
                0
            ]
        if self.engine == "gemini":
            parts = [dict(text="".join(self.text))] if self.text else []
            return self.google(parts + self.google_tools(), final=True, stream=False)
        return self.response


async def chat_chunks(upstream):
    if "text/event-stream" not in upstream.headers.get("Content-Type", "").lower():
        yield json.loads(await upstream.read())
        return
    async for line in upstream.content:
        if line.startswith(b"data:"):
            data = line[5:].strip()
            if data == b"[DONE]":
                return
            if data:
                yield json.loads(data)
