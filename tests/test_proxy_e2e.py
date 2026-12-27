"""Offline E2E tests for seam's isolated profiles and HTTP/SSE + WebSocket + Anthropic loopback DLP proxy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp

from seam.isolation import (
    PROXY_PLACEHOLDER_TOKEN,
    SeamCredentials,
    provision_claude_home,
    provision_codex_home,
    verify_global_configs_untouched,
)
from seam.proxy import SeamLoopbackProxy
from seam.redact import redact_api_payload
from tests.mock_pirten import MockPirtenServer


def test_isolation_never_touches_global_configs(tmp_path: Path):
    creds = SeamCredentials(
        upstream_url="https://api.pirten.com",
        api_key="sk-real-secret-never-written-to-child-home",
    )
    codex_home, codex_env = provision_codex_home(proxy_port=19876, creds=creds, seam_home=tmp_path)
    claude_home, claude_env = provision_claude_home(proxy_port=19876, creds=creds, seam_home=tmp_path)

    info = verify_global_configs_untouched(tmp_path)
    assert info["codex_isolated"] is True
    assert info["claude_isolated"] is True

    # Real upstream API key MUST NOT appear in child config files or child env!
    codex_toml = (codex_home / "config.toml").read_text(encoding="utf-8")
    claude_json = (claude_home / "settings.json").read_text(encoding="utf-8")
    assert creds.api_key not in codex_toml
    assert creds.api_key not in claude_json
    assert PROXY_PLACEHOLDER_TOKEN in codex_toml
    assert PROXY_PLACEHOLDER_TOKEN in claude_json
    assert codex_env["OPENAI_API_KEY"] == PROXY_PLACEHOLDER_TOKEN
    assert claude_env["ANTHROPIC_AUTH_TOKEN"] == PROXY_PLACEHOLDER_TOKEN
    assert "http://127.0.0.1:19876" in codex_toml
    assert "http://127.0.0.1:19876" in claude_json
    assert (claude_home / ".claude.json").exists()
    assert (claude_home / "hooks" / "block_compact.py").exists()


def test_api_payload_redaction_preserves_protocol_and_normal_code():
    payload = {
        "model": "gpt-6.3-astra",
        "instructions": "System instructions stay untouched even if mentioning examples",
        "input": [
            {
                "type": "function_call_output",
                "call_id": "call_abc1234567890",
                "output": (
                    "interface AuthReq { authorization: string | undefined; }\n"
                    "const tok = process.env.ADMIN_TOKEN;\n"
                    "$env:PGPASSWORD='MyRealPgPass99';\n"
                    'curl -H "Authorization: Bearer superSecretTok99" https://api.example.com/v1'
                ),
            },
            {
                "type": "reasoning",
                "encrypted_content": "gAAAAABencryptedOpaqueBlobToken1234567890abcdef",
            },
        ],
    }
    cleaned, hits = redact_api_payload(payload)
    assert "env_secret_assign" in hits
    assert "auth_header_code" in hits
    out_txt = cleaned["input"][0]["output"]
    assert "MyRealPgPass99" not in out_txt
    assert "superSecretTok99" not in out_txt
    assert "interface AuthReq { authorization: string | undefined; }" in out_txt
    assert "process.env.ADMIN_TOKEN" in out_txt
    assert "https://api.example.com/v1" in out_txt
    # Protocol metadata & encrypted reasoning stay 100% intact!
    assert cleaned["input"][0]["call_id"] == "call_abc1234567890"
    assert cleaned["input"][1]["encrypted_content"] == "gAAAAABencryptedOpaqueBlobToken1234567890abcdef"


def test_e2e_loopback_proxy_http_sse_ws_anthropic_and_live_dlp():
    async def _run():
        upstream = MockPirtenServer(expected_key="sk-real-pirten-key-999")
        uport = await upstream.start()
        errors: list[tuple[int, str, str | None]] = []
        redacts: list[list[str]] = []

        proxy = SeamLoopbackProxy(
            SeamCredentials(upstream_url=f"http://127.0.0.1:{uport}", api_key="sk-real-pirten-key-999"),
            dlp_guard=True,
            on_upstream_error=lambda code, txt, reason: errors.append((code, txt, reason)),
            on_redact=lambda hits: redacts.append(hits),
        )
        pport = await proxy.start()

        try:
            async with aiohttp.ClientSession() as cli:
                # 1. OpenAI/Codex HTTP SSE with tool_output containing real password + auth header -> live scrubbed!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/responses",
                    headers={"Authorization": f"Bearer {PROXY_PLACEHOLDER_TOKEN}"},
                    json={
                        "model": "gpt-6.3-astra",
                        "input": [
                            {
                                "type": "function_call_output",
                                "output": "ok $env:PGPASSWORD='MyRealPgPass99' Authorization: Bearer secret12345",
                            }
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    body = await resp.text()
                    assert "response.completed" in body

                assert proxy.telemetry.api_calls == 1
                assert proxy.telemetry.last_input_tokens == 50_000
                assert proxy.telemetry.last_cached_tokens == 45_000
                assert proxy.telemetry.redacted_requests == 1
                assert redacts

                # 2. OpenAI/Codex WebSocket (`responses_websockets_v2`) -> live scrubbed + telemetry counted!
                async with cli.ws_connect(
                    f"ws://127.0.0.1:{pport}/v1/responses",
                    headers={"Authorization": f"Bearer {PROXY_PLACEHOLDER_TOKEN}"},
                ) as ws:
                    await ws.send_str(
                        json.dumps(
                            {
                                "type": "response.create",
                                "input": [{"type": "message", "content": "Authorization: Bearer wsSecret88"}],
                            }
                        )
                    )
                    reply = json.loads(await ws.receive_str())
                    assert reply["type"] == "response.completed"

                assert proxy.telemetry.api_calls == 2
                assert proxy.telemetry.last_input_tokens == 64_000
                assert "wsSecret88" not in json.dumps(upstream.ws_received_frames)

                # 3. Claude Code Anthropic `/v1/messages` SSE -> effective context = 12K + 80K + 8K = 100K!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN, "anthropic-version": "2023-06-01"},
                    json={
                        "model": "gpt-6.3-astra",
                        "messages": [
                            {
                                "role": "user",
                                "content": "log: $env:PGPASSWORD='MyRealPgPass99' interface A { authorization: string }",
                            }
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    txt = await resp.text()
                    assert "message_stop" in txt

                assert proxy.telemetry.api_calls == 3
                assert proxy.telemetry.last_input_tokens == 100_000
                assert proxy.telemetry.last_cached_tokens == 80_000
                # Normal TypeScript code preserved while password scrubbed
                last_claude_sent = json.dumps(upstream.received_payloads[-1])
                assert "MyRealPgPass99" not in last_claude_sent
                assert "authorization: string" in last_claude_sent

                # 4. Upstream 400 compact error detected cleanly
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/responses",
                    headers={"Authorization": f"Bearer {PROXY_PLACEHOLDER_TOKEN}"},
                    json={"model": "gpt-6.3-astra", "input": [{"type": "message", "content": "[TRIGGER_COMPACT_400]"}]},
                ) as resp:
                    assert resp.status == 400
                assert errors and errors[-1][0] == 400
                assert errors[-1][2] == "Pirten 禁压缩"

                # Verify upstream ALWAYS received real key, NEVER placeholder
                assert all("sk-real-pirten-key-999" in h for h in upstream.received_auth_headers)
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())
