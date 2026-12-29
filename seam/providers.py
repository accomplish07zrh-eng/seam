"""Desktop provider settings and read-only model discovery."""

import asyncio
import json
import re
import time
from urllib.parse import urlsplit

import aiohttp

FORMATS = {
    "codex": ("responses", "chat"),
    "claude": ("auto", "messages", "responses", "chat"),
    "gemini": ("gemini", "chat"),
}


class ProviderError(ValueError):
    """Validation messages that may be shown to the user."""


def connection_url(value):
    if not isinstance(value, str):
        raise ProviderError("请检查接口地址")
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ProviderError("请检查接口地址和端口") from None
    if (
        not host
        or port == 0
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or ("\\" in value or any(c.isspace() or ord(c) < 32 for c in value))
    ):
        raise ProviderError("请填写接口根地址，不含账号、密钥或查询参数")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
    ):
        raise ProviderError("请使用 HTTPS 或本机 HTTP 地址")
    suffix = re.search(
        r"/(?:v1beta(?:/models)?|v1(?:/models|/responses|/chat/completions|/messages)?)$", parsed.path
    )
    return value[: -len(suffix[0])] if suffix else value


def valid_model(value):
    # A model is also used in CLI flags, a TOML literal and Gemini paths.
    return (
        isinstance(value, str)
        and re.fullmatch(r"[\w][\w./:@+-]{0,199}", value)
        and ".." not in value
        and not value.startswith("sk-")
    )


def settings(creds, msg, *, saving=False):
    engine = msg["engine"]
    if engine not in FORMATS:
        raise ProviderError("未知引擎")
    old_url, old_key = creds.connection(engine)
    key = msg.get("key", "")
    model = msg.get("model", getattr(creds, engine + "_model"))
    fmt = msg.get("format", getattr(creds, engine + "_format"))
    if fmt not in FORMATS[engine]:
        raise ProviderError("此引擎不支持所选接口格式")
    if not isinstance(key, str) or not isinstance(model, str):
        raise ProviderError("接口配置格式错误")
    key, model = key.strip(), model.strip()
    if fmt == "gemini":
        model = model.removeprefix("models/")
    if key and (not key.isascii() or not key.isprintable() or " " in key):
        raise ProviderError("请检查密钥，不能包含空格或换行")
    url = connection_url(msg.get("url", old_url))
    if not key and (old_url == url or (old_key and connection_url(old_url) == url)):
        key = old_key
    if not key and (
        saving or msg.get("type") == "models" or (old_key and old_url != url and not msg.get("addressOnly"))
    ):
        raise ProviderError("首次设置或更换接口地址时，请同时填写该引擎的密钥")
    if any(k and (k in url or k in model) for k in [key, *creds.all_secret_keys()]):
        raise ProviderError("请将密钥填入单独的密钥框")
    if saving and not valid_model(model):
        raise ProviderError("请选择或输入有效的模型 ID")
    return url, key, fmt, model


def model_ids(payload, secrets):
    rows = payload
    if isinstance(payload, dict) and not payload.get("error"):
        rows = payload.get("data", payload.get("models"))
        if isinstance(rows, dict):
            rows = rows.get("models")
    if not isinstance(rows, list):
        raise ProviderError("接口返回的不是模型列表，请检查格式和根地址")
    ids = {}
    for row in rows:
        name = (row.get("id") or row.get("name") or row.get("model")) if isinstance(row, dict) else row
        if isinstance(name, str):
            name = name.strip().removeprefix("models/")
        if valid_model(name) and not any(k and k in name for k in secrets):
            ids[name] = None
    if rows and not ids:
        raise ProviderError("返回了列表，但没有可识别的模型 ID")
    return list(ids)


async def check_provider(creds, msg):
    """Never follow redirects with credentials, echo upstream bodies, or generate tokens."""
    start = time.monotonic()
    fetch = msg["type"] == "models"
    try:
        base, key, fmt, model = settings(creds, msg)
        if fmt == "auto":
            fmt = (
                "responses"
                if "pirten.com" in base.lower() and model.lower().startswith("gpt-")
                else "messages"
            )
        headers = {"Authorization": "Bearer " + key}
        if fmt == "messages":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        if fmt == "gemini":
            headers = {"x-goog-api-key": key}
        route = "/v1beta/models" if fmt == "gemini" else "/v1/models"
        ids, params, seen = {}, {}, set()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=9)) as client:
            if not key or msg.get("addressOnly"):
                async with client.head(base, allow_redirects=False) as resp:
                    return dict(ok=True, message=f"地址可达 · HTTP {resp.status} · 未发送密钥")
            while True:
                async with client.get(
                    base + route, headers=headers, params=params, allow_redirects=False
                ) as resp:
                    if resp.status != 200:
                        reason = {
                            401: "密钥无效或已过期",
                            403: "模型目录访问受限，可手填模型 ID",
                            404: "未提供模型目录，请核对地址或手填模型",
                            429: "请求限流，请稍后再试",
                        }.get(resp.status, "请核对接口地址与协议")
                        raise ProviderError(f"HTTP {resp.status} · {reason}")
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > 4 * 1024 * 1024:
                            raise ProviderError("模型目录响应过大")
                    payload = json.loads(body)
                ids.update(dict.fromkeys(model_ids(payload, [key, *creds.all_secret_keys()])))
                if not fetch or not isinstance(payload, dict):
                    break
                token = payload.get("nextPageToken")
                if token:
                    params = {"pageToken": token}
                elif payload.get("has_more") and payload.get("last_id"):
                    token = payload["last_id"]
                    params = {"after_id": token}
                else:
                    break
                if not isinstance(token, str) or token in seen or len(seen) >= 50 or key in token:
                    raise ProviderError("模型目录分页异常，请稍后重试")
                seen.add(token)
        ms = round((time.monotonic() - start) * 1000)
        if not fetch:
            return dict(ok=True, message=f"模型目录可达 · HTTP 200 · {ms} ms · 未测试生成")
        label = f"已拉取 {len(ids)} 个模型" if ids else "目录为空，可手填模型 ID"
        return dict(ok=True, models=list(ids), message=f"{label} · {ms} ms")
    except (json.JSONDecodeError, UnicodeError):
        return dict(ok=False, message="接口未返回有效的 JSON 模型列表")
    except ProviderError as exc:
        return dict(ok=False, message=str(exc))
    except asyncio.TimeoutError:
        return dict(ok=False, message="请求超时，请检查接口和网络")
    except (aiohttp.ClientError, OSError, ValueError, RecursionError):
        return dict(ok=False, message="无法连接，请检查网络、地址和证书")
