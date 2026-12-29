"""Task plans shared by the desktop queue and the new-task preview."""
import json
import re

import aiohttp

from .providers import settings
from .redact import redact_text


def assignments(msg, engines):
    """Normalize the structured protocol and keep older line-based clients working."""
    count = msg.get("count", 1)
    if type(count) is not int or count < 1:
        raise ValueError("任务数必须是正整数")
    rows = msg.get("jobs")
    if rows is None:
        lines = [s.strip() for s in msg.get("prompts", "").splitlines() if s.strip()]
        if lines and len(lines) != count:
            raise ValueError("任务数与指令数不一致")
        rows = [dict(prompt=lines[i] if lines else "") for i in range(count)]
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("请核对任务数和分工")
    if msg.get("sid") and (count != 1 or "jobs" in msg or msg.get("prompts")):
        raise ValueError("恢复任务需要单独选择一个会话")
    limit = msg.get("parallelism", 0)
    if type(limit) is not int or limit < -1:
        raise ValueError("请核对并发数")
    result = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("任务格式不正确")
        engine = row.get("engine", msg["engine"])
        text = row.get("prompt", "")
        deps = [i - 1] if msg.get("serial") and i > 1 else row.get("needs", [])
        if not isinstance(deps, list) or any(type(n) is not int or not 1 <= n < i for n in deps):
            raise ValueError(f"任务 {i} 只能依赖编号更小的任务")
        if engine != msg["engine"] and (engine not in engines or msg["engine"] not in engines):
            raise ValueError("只有 AI 任务可以混合引擎")
        if not isinstance(text, str) or "\0" in text:
            raise ValueError(f"任务 {i} 的指令格式不正确")
        text = text.strip()
        if text and (engine not in engines or len(text) > 1800 or text.startswith("-")):
            raise ValueError(f"任务 {i} 需使用 AI 引擎，指令最多 1800 字且不能以减号开头")
        result.append((engine, text, list(dict.fromkeys(deps))))
    return result


def capacity(plan, tasks, memory, reserve):
    """Positive = fixed batch size, zero = unlimited, -1 = live memory estimate."""
    limit = plan.get("parallelism", 0)
    if not limit:
        return ""
    active = [t for t in tasks if t["plan"].get("batch") == plan["batch"]
              and t["state"] not in ("queued", "completed", "failed")]
    if limit > 0:
        return f"等待空位 · 已启动 {len(active)} / {limit}" if len(active) >= limit else ""
    if not memory:
        return ""
    headroom = min(memory["free"] - max(reserve, 1024), memory["available"] - 1024)
    cost = max([512, *(t.get("rss") or 0 for t in active)])
    # Account for processes that haven't shown up in the first resource sample.
    if headroom < cost * (1 + sum(not t.get("rss") for t in active)):
        return f"智能调度 · 等待约 {cost} MiB 可用余量"
    return ""


def split_result(text):
    blocks = re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", text.replace("\r\n", "\n").strip())
    if any(not block.strip() or len(block.strip()) > 1800 or block.lstrip().startswith("-")
           for block in blocks):
        raise ValueError("分工篇幅或格式不合适，请调整目标后重试")
    return "\n\n".join(block.strip() for block in blocks)


async def suggest(creds, engine, goal):
    """One explicit, text-only planning request. No tools or repository access."""
    if not goal.strip() or len(goal) > 8000:
        raise ValueError("请填写 1 至 8000 字的项目目标")
    for secret in creds.all_secret_keys():
        if secret:
            goal = goal.replace(secret, "[REDACTED]")
    text = ("请将项目目标拆成可独立执行的中文任务，按前置工作在先的顺序输出。"
            "只输出任务正文，每项首行写职责，随后写修改范围、依赖和验收标准。"
            "任务内部允许换行，任务之间留一个空行。不要前言、代码围栏或项目符号，"
            "每项最多 1800 字。不要执行任务或请求密钥。\n\n" + redact_text(goal))
    return split_result(await request_text(creds, engine, text))


async def request_text(creds, engine, text, *, meter=None):
    base, key, fmt, model = settings(creds, dict(engine=engine), saving=True)
    for secret in creds.all_secret_keys():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    if fmt == "auto":
        fmt = "responses" if "pirten.com" in base.lower() and model.lower().startswith("gpt-") else "messages"
    headers = {"Authorization": "Bearer " + key}
    body = dict(model=model, messages=[dict(role="user", content=text)])
    if fmt == "responses":
        path = "/v1/responses"
        body = dict(model=model, input=text, store=False)
    elif fmt == "messages":
        path = "/v1/messages"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        body["max_tokens"] = 4096
    elif fmt == "gemini":
        path = f"/v1beta/models/{model}:generateContent"
        headers = {"x-goog-api-key": key}
        body = dict(contents=[dict(role="user", parts=[dict(text=text)])])
    else:
        path = "/v1/chat/completions"
    if meter and (reason := meter.reserve()):
        raise ValueError(reason)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as client:
            async with client.post(base + path, headers=headers, json=body, allow_redirects=False) as resp:
                if resp.status != 200:
                    raise ValueError(f"模型请求失败 · HTTP {resp.status}")
                data = json.loads(await resp.read())
        if meter:
            usage = data.get("usage") or data.get("usageMetadata") or {}
            inputs = usage.get("input_tokens", usage.get("prompt_tokens", usage.get("promptTokenCount", 0)))
            outputs = usage.get("output_tokens", usage.get("completion_tokens", usage.get("candidatesTokenCount", 0)))
            meter.record(max(0, int(inputs or 0)), max(0, int(outputs or 0)))
        if fmt == "responses":
            result = "".join(c["text"] for m in data["output"] for c in m.get("content", [])
                             if c.get("type") == "output_text")
        elif fmt == "messages":
            result = "".join(c["text"] for c in data["content"] if c.get("type") == "text")
        elif fmt == "gemini":
            result = "".join(c.get("text", "") for c in data["candidates"][0]["content"]["parts"]
                             if not c.get("thought"))
        else:
            result = data["choices"][0]["message"]["content"]
        if not isinstance(result, str):
            raise TypeError
    except (KeyError, TypeError, IndexError, AttributeError, json.JSONDecodeError, aiohttp.ClientError,
            TimeoutError, UnicodeError) as e:
        raise ValueError("模型请求超时或未返回可用的文本") from e
    for secret in creds.all_secret_keys():
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return redact_text(result).strip()
