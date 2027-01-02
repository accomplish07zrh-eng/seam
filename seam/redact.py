"""Aggressive, code-safe secret & auth-header redaction engine (text + API payload JSON aware).

Design goal: scrub real/example credentials, tokens, DB passwords, cookies, private keys,
and literal HTTP auth-header code snippets thoroughly WITHOUT corrupting normal source code
(file paths, TypeScript/Python type annotations, variable references like `req.body.password`
or `process.env.TOKEN`, git SHAs, stack traces, or API protocol metadata).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

# Values that represent code types, boolean/null literals, or variable references — NEVER redact these.
_SAFE_CODE_VALUE_RE = re.compile(
    r"^(?:"
    r"\[REDACTED:[^\]]+\]"
    r"|true|false|null|none|nil|undefined|nan|empty|optional|required"
    r"|str|string|int|integer|float|bool|boolean|number|bytes|any|unknown|object|dict|list|void|never"
    r"|process\.env\.[A-Za-z0-9_]+|os\.(?:environ|getenv)\b.*|\$env:[A-Za-z0-9_]+"
    r"|(?:req|res|ctx|cfg|config|opts|options|params|body|query|headers|env|self|this|props|state|user|account)\.[A-Za-z0-9_.]+"
    r")$",
    re.IGNORECASE,
)

_HIGH_ENTROPY_CONTEXT_RE = re.compile(
    r"(?i)(?:secret|token|passwd|password|api[_-]?key|apikey|private[_-]?key|credential|hmac|signing|encryption|master[_-]?key|auth)"
)
_GIT_SHA_CONTEXT_RE = re.compile(r"(?i)\b(?:commit|head|merge|rebase|cherry-pick|sha|ref|rev|parent|tree|blob)\s*$")

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # 1. Private keys (multi-line PEM/PGP & single-line JSON-escaped PEM)
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
        ),
    ),
    (
        "private_key_inline",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:\\n|[^\n\"']){16,}"),
    ),
    # 2. Well-known vendor / cloud / SaaS / webhook tokens
    ("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{32,}\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("xai_key", re.compile(r"\bxai-[A-Za-z0-9_-]{32,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{18,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("aliyun_key", re.compile(r"\bLTAI[A-Za-z0-9]{16,24}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("google_oauth", re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b")),
    ("stripe_webhook", re.compile(r"\bwhsec_[0-9A-Za-z]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{16,}")),
    ("discord_webhook", re.compile(r"https://discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}")),
    ("telegram_bot", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("sendgrid_key", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b")),
    ("resend_key", re.compile(r"\bre_[A-Za-z0-9_]{20,}\b")),
    ("supabase_token", re.compile(r"\bsbp_[a-f0-9]{30,}\b")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b")),
    ("pypi_token", re.compile(r"\bpypi-[A-Za-z0-9_-]{30,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{4,})?\b"),
    ),
    # 3. HTTP auth-header literals & auth schemes (Pirten compliance filter triggers, incl. JSON-escaped quotes!)
    (
        "auth_header_call",
        re.compile(
            r"(?i)\b(?:setHeader|append|set)\s*\(\s*\\?['\"`](?:proxy-)?authorization\\?['\"`]\s*,\s*[^)\n]{1,120}\)"
        ),
    ),
    (
        "auth_header_bracket_assign",
        re.compile(
            r"(?i)\[\s*\\?['\"`](?:proxy-)?authorization\\?['\"`]\s*\]\s*=\s*[^\n,;}\]]{1,120}"
        ),
    ),
    (
        "auth_header_quoted",
        re.compile(
            r"(?i)(\\?['\"`])(?:proxy-)?authorization\s*:\s*[^'\"`\n]{1,120}\1"
        ),
    ),
    (
        "auth_header_code",
        re.compile(
            r"(?i)((?:\\?['\"`])?\b(?:proxy-)?authorization\b(?:\\?['\"`])?\s*[:=]\s*)((?:\\?['\"`][^'\"`\n]{1,120}\\?['\"`])|[^\n,;}\]]{1,120})"
        ),
    ),
    (
        "curl_basic_auth",
        re.compile(r"(?i)(\bcurl\b[^\n]{0,120}\s(?:-u|--user)\s+['\"`]*)([^\s'\"`]+:[^\s'\"`]+)(['\"`]*)"),
    ),
    (
        "bearer_token",
        re.compile(
            r"(?i)\bBearer\s+(?:\$\{[^}\n]{1,60}\}|\{[^}\n]{1,60}\}|<[^>\n]{1,60}>|['\"`]?[A-Za-z0-9._~+/=-]{3,}['\"`]?)"
        ),
    ),
    (
        "basic_auth",
        re.compile(
            r"(?i)\bBasic\s+(?:\$\{[^}\n]{1,60}\}|\{[^}\n]{1,60}\}|<[^>\n]{1,60}>|(?:(?=[A-Za-z0-9+/=]{8,})(?:(?=[A-Za-z0-9+/]*={1,2}\b)|(?=.*[0-9])(?=.*[A-Za-z])|(?=.*[+/])|(?=.*[A-Z])(?=.*[a-z])[A-Za-z0-9+/=]{16,})[A-Za-z0-9+/=]{8,}))"
        ),
    ),
    (
        "cookie_header",
        re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)([^\n'\"`]*=[^\n'\"`]{4,})"),
    ),
    (
        "auth_header_kv",
        re.compile(
            r"(?i)\b((?:x-api-key|x-auth-token|x-admin-token|x-access-token|x-secret-key|x-csrf-token|x-signature|x-webhook-secret)\s*[:=]\s*['\"`]*)([^\s'\"`,;}\]]{4,})"
        ),
    ),
    # 4. Connection strings & URL query credentials
    (
        "db_url_credential",
        re.compile(
            r"(?i)\b((?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis(?:s)?|amqp(?:s)?|mssql|https?|s?ftp)://[^:\s/'\"`]+:)([^@\s/'\"`]+)(@)"
        ),
    ),
    (
        "url_query_secret",
        re.compile(
            r"(?i)([?&](?:api_?key|token|access_?token|refresh_?token|secret|password|passwd|auth|sig|signature|client_secret)=)([^&\s'\"`<>]{4,})"
        ),
    ),
    # 5. PowerShell / Shell / .env / JSON / YAML / Code secret assignments (code-safelist protected)
    (
        "env_secret_assign",
        re.compile(
            r"(?i)(\$(?:env:)?[A-Z0-9_]*(?:PASSWORD|PASSWD|_PWD|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|CREDENTIAL)\s*=\s*['\"`]*)([^\s'\"`;]{3,})"
        ),
    ),
    (
        "dotenv_secret_line",
        re.compile(
            r"(?m)(?<![A-Za-z0-9_])((?:export\s+)?[A-Z][A-Z0-9_]*(?:PASSWORD|PASSWD|_PWD|SECRET|TOKEN|API_?KEY|APIKEY|PRIVATE_?KEY|ACCESS_?KEY|CREDENTIAL|DSN|WEBHOOK)\s*=\s*['\"`]*)([^\s'\"`#;]{3,})"
        ),
    ),
    (
        "generic_secret_kv",
        re.compile(
            r"(?i)\b((?:[a-z0-9_]*?(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|admin[_-]?token|admin[_-]?key|secret[_-]?key|client[_-]?secret|jwt[_-]?secret|signing[_-]?key|encryption[_-]?key|master[_-]?key|cookie[_-]?secret|session[_-]?secret|webhook[_-]?secret|pgpassword|db[_-]?pass(?:word)?|password|passwd|auth[_-]?token|private[_-]?key))\s*[:=]\s*['\"`]*)([^\s'\"`,;}\])]{4,})"
        ),
    ),
]

_GROUP2_SAFE_RULES = {
    "cookie_header",
    "auth_header_kv",
    "url_query_secret",
    "env_secret_assign",
    "dotenv_secret_line",
    "generic_secret_kv",
}
_HIGH_ENTROPY_VAL_RE = re.compile(
    r"""(?P<prefix>[:=]\s*['"`])(?P<val>[A-Fa-f0-9]{32,}|(?=[A-Za-z0-9+/=_-]{32,})(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9+/=_-]{32,})(?P<suffix>['"`])"""
)

# API protocol metadata keys that MUST NEVER be touched when scrubbing live OpenAI/Anthropic/Gemini request JSON!
_PROTOCOL_UNTOUCHED_KEYS = {
    "id",
    "call_id",
    "tool_use_id",
    "item_id",
    "previous_response_id",
    "model",
    "type",
    "role",
    "name",
    "status",
    "encrypted_content",
    "signature",
    "thinking_signature",
    "thoughtSignature",
    "thought_signature",
    "media_type",
    "mimeType",
    "inlineData",
    "fileData",
    "data",
    "cache_control",
    "tools",
    "tool_choice",
    "instructions",
    "system",
    "systemInstruction",
    "reasoning",
    "metadata",
}


def _is_safe_code_value(val: str) -> bool:
    s = val.strip().rstrip(";,)}]")
    if not s:
        return True
    if s.startswith("[REDACTED:") and ("]" not in s or s.endswith("]")):
        return True
    if "|" in s:
        parts = [p.strip() for p in s.split("|") if p.strip()]
        if parts and all(_is_safe_code_value(p) for p in parts):
            return True
    if _SAFE_CODE_VALUE_RE.match(s):
        return True
    if ("/" in s or "\\" in s) and not s.startswith(("http://", "https://")):
        if re.search(
            r"\.(?:ts|tsx|js|jsx|py|rs|go|gd|gdshader|gdshaderinc|md|json|toml|yaml|yml|sql|ps1|sh)$",
            s,
            re.I,
        ):
            return True
    return False


def _scrub_high_entropy_lines(text: str, hits: list[str]) -> str:
    """Scrub long high-entropy literals ONLY on lines mentioning secret/auth context (never git SHAs)."""
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        if _HIGH_ENTROPY_CONTEXT_RE.search(line):
            def _repl_he(m: re.Match[str]) -> str:
                before = line[: m.start()]
                if _GIT_SHA_CONTEXT_RE.search(before):
                    return m.group(0)
                val = m.group("val")
                if "[REDACTED:" in val or _is_safe_code_value(val):
                    return m.group(0)
                if "high_entropy_secret" not in hits:
                    hits.append("high_entropy_secret")
                return f"{m.group('prefix')}[REDACTED:high_entropy_secret]{m.group('suffix')}"

            line = _HIGH_ENTROPY_VAL_RE.sub(_repl_he, line)
        out_lines.append(line)
    return "".join(out_lines)


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Aggressively redact credential & auth-header patterns while preserving normal source code."""
    out, hits = _redact(text)
    return out, list(hits)


# Every request carries the whole conversation again. Scrubbing 600 KB takes seconds on the one event loop
# that also drains all terminals, so each text is scanned once.
@lru_cache(maxsize=16384)
def _redact(text: str) -> tuple[str, tuple[str, ...]]:
    if not text:
        return "", ()
    hits: list[str] = []
    out = text
    for name, pattern in _SECRET_PATTERNS:
        if name in ("db_url_credential", "curl_basic_auth"):
            def _repl_three(match: re.Match[str], rule_name: str = name) -> str:
                val = match.group(2)
                if val.startswith("[REDACTED:"):
                    return match.group(0)
                if rule_name not in hits:
                    hits.append(rule_name)
                return f"{match.group(1)}[REDACTED:{rule_name}]{match.group(3)}"

            out = pattern.sub(_repl_three, out)
        elif name == "auth_header_quoted":
            def _repl_quoted(match: re.Match[str]) -> str:
                if "[REDACTED:" in match.group(0):
                    return match.group(0)
                if "auth_header_code" not in hits:
                    hits.append("auth_header_code")
                q = match.group(1)
                return f"{q}[REDACTED:auth_header_code]{q}"

            out = pattern.sub(_repl_quoted, out)
        elif name == "auth_header_code":
            def _repl_auth(match: re.Match[str], rule_name: str = name) -> str:
                rhs = match.group(2).strip()
                if _is_safe_code_value(rhs):
                    return match.group(0)
                if rule_name not in hits:
                    hits.append(rule_name)
                return f"[REDACTED:{rule_name}]"

            out = pattern.sub(_repl_auth, out)
        elif name in _GROUP2_SAFE_RULES:
            def _repl_group(match: re.Match[str], rule_name: str = name) -> str:
                val = match.group(2)
                if _is_safe_code_value(val):
                    return match.group(0)
                if rule_name not in hits:
                    hits.append(rule_name)
                return f"{match.group(1)}[REDACTED:{rule_name}]"

            out = pattern.sub(_repl_group, out)
        else:
            def _repl_full(match: re.Match[str], rule_name: str = name) -> str:
                if "[REDACTED:" in match.group(0):
                    return match.group(0)
                if rule_name not in hits:
                    hits.append(rule_name)
                return f"[REDACTED:{rule_name}]"

            out = pattern.sub(_repl_full, out)

    out = _scrub_high_entropy_lines(out, hits)
    return text if out == text else out, tuple(hits)


def redact_text(text: str) -> str:
    cleaned, _ = redact_secrets(text)
    return cleaned


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    return obj


def _scrub_json_node(node: Any, hits: list[str], *, parent_key: str = "") -> Any:
    """Recursively scrub message/tool text fields in OpenAI Responses & Anthropic Messages payloads.

    NEVER touches encrypted reasoning blobs, signatures, tool definitions, system prompts,
    or protocol IDs so prompt-cache prefixes stay 100% intact!
    """
    if isinstance(node, str):
        if parent_key in _PROTOCOL_UNTOUCHED_KEYS:
            return node
        # Only scrub meaningful text/content/output fields (never short identifiers)
        if len(node) < 6:
            return node
        # Handle JSON-inside-JSON strings (e.g. OpenAI function_call.arguments or JSON tool_result)
        stripped = node.strip()
        if len(stripped) >= 12 and ((stripped[0] == "{" and stripped[-1] == "}") or (stripped[0] == "[" and stripped[-1] == "]")):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    inner_hits: list[str] = []
                    scrubbed_obj = _scrub_json_node(parsed, inner_hits, parent_key="")
                    if inner_hits:
                        for h in inner_hits:
                            if h not in hits:
                                hits.append(h)
                        node = json.dumps(scrubbed_obj, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                pass
        cleaned, local_hits = redact_secrets(node)
        for h in local_hits:
            if h not in hits:
                hits.append(h)
        return cleaned
    if isinstance(node, list):
        return [_scrub_json_node(item, hits, parent_key=parent_key) for item in node]
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _PROTOCOL_UNTOUCHED_KEYS:
                out[k] = v
            else:
                out[k] = _scrub_json_node(v, hits, parent_key=k)
        return out
    return node


def redact_api_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Safely scrub outbound OpenAI Responses (`input`), Anthropic Messages (`messages`), or Gemini (`contents`) bodies.

    Preserves `system`, `systemInstruction`, `instructions`, `tools`, `encrypted_content`, `signature`,
    `thoughtSignature`, and all IDs verbatim so prompt cache hit rates remain untouched unless a real
    secret/auth-header literal appears in content.
    """
    hits: list[str] = []
    if not isinstance(payload, dict):
        return payload, hits
    out = dict(payload)
    for field in ("input", "messages", "contents"):
        if field in out and out[field] is not None:
            out[field] = _scrub_json_node(out[field], hits, parent_key=field)
    return out, hits
