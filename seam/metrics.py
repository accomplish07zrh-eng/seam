"""Dual-engine (OpenAI Responses + Anthropic Messages) token & call accounting and watermark checks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import HandoffThresholds

_UPSTREAM_LIMIT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Pirten 禁压缩", re.compile(r"不支持上下文压缩|compaction.{0,20}not supported", re.IGNORECASE)),
    (
        "Pirten 认证头代码拦截",
        re.compile(r"接口认证头代码|不转发含认证头|隐私与合规校验冲突|避开该文件/代码片段", re.IGNORECASE),
    ),
    (
        "Pirten 密钥/凭据拦截",
        re.compile(r"疑似真实密钥|密钥/私钥/凭据|已拦截未转发|脱敏后重试", re.IGNORECASE),
    ),
    (
        "单会话轮次/调用上限",
        re.compile(
            r"100\s*(?:轮|次)|(?:调用|轮次).*?(?:上限|超限)|新开(?:一个)?会话|please start a new session",
            re.IGNORECASE,
        ),
    ),
    (
        "上下文长度超限",
        re.compile(
            r"context[_ ]?length[_ ]?exceeded|maximum context length|250k|输入(?:长度|上下文).*?超限",
            re.IGNORECASE,
        ),
    ),
]


def detect_upstream_limit_reason(error_text: str | None) -> str | None:
    if not error_text:
        return None
    candidate = error_text
    if "\\u" in candidate:
        try:
            import json as _json

            parsed = _json.loads(candidate)
            candidate = _json.dumps(parsed, ensure_ascii=False)
        except Exception:
            candidate = re.sub(
                r"\\u([0-9a-fA-F]{4})",
                lambda m: chr(int(m.group(1), 16)),
                candidate,
            )
    for label, pat in _UPSTREAM_LIMIT_PATTERNS:
        if pat.search(candidate):
            return label
    return None


def compute_openai_context_tokens(usage: dict[str, Any]) -> tuple[int, int, int]:
    """Compute `(effective_input_tokens, cached_tokens, output_tokens)` for OpenAI Responses usage."""
    raw_in = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
    details = usage.get("input_tokens_details") or {}
    cached = int(
        (details.get("cached_tokens") if isinstance(details, dict) else 0)
        or usage.get("cachedInputTokens")
        or 0
    )
    out = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
    total = int(usage.get("total_tokens") or usage.get("totalTokens") or 0)
    if total > 0 and raw_in + out < total and abs((raw_in + cached + out) - total) <= 64:
        eff_in = raw_in + cached
    else:
        eff_in = max(raw_in, cached)
    return eff_in, cached, out


def compute_anthropic_context_tokens(usage: dict[str, Any]) -> tuple[int, int, int]:
    """Compute `(effective_input_tokens, cached_tokens, output_tokens)` for Anthropic Messages usage.

    Anthropic's `input_tokens` excludes cached/cache-creation tokens, so effective context window
    consumption is `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`.
    """
    raw_in = int(usage.get("input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    eff_in = raw_in + cache_read + cache_write
    return eff_in, cache_read, out


def compute_gemini_context_tokens(usage: dict[str, Any]) -> tuple[int, int, int]:
    """Compute `(effective_input_tokens, cached_tokens, output_tokens)` for Gemini `usageMetadata`."""
    prompt_tok = int(usage.get("promptTokenCount") or usage.get("input_tokens") or 0)
    cached_tok = int(usage.get("cachedContentTokenCount") or usage.get("cached") or 0)
    cand_tok = int(usage.get("candidatesTokenCount") or usage.get("output_tokens") or 0)
    thought_tok = int(usage.get("thoughtsTokenCount") or 0)
    eff_in = max(prompt_tok, cached_tok)
    return eff_in, cached_tok, cand_tok + thought_tok


@dataclass
class PartMetrics:
    part_index: int
    thread_id: str
    engine: str = "codex"
    user_turns: int = 0
    api_calls: int = 0
    last_input_tokens: int = 0
    last_cached_tokens: int = 0
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    redacted_count: int = 0
    _seen_fingerprints: set[tuple[int, int, int]] = field(default_factory=set, repr=False)

    @property
    def cache_hit_rate(self) -> float | None:
        if self.total_input_tokens <= 0:
            return None
        return min(1.0, max(0.0, self.total_cached_tokens / self.total_input_tokens))

    def record_call(
        self,
        *,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        dedup_key: tuple[int, int, int] | None = None,
    ) -> bool:
        if dedup_key is not None:
            if dedup_key in self._seen_fingerprints:
                return False
            self._seen_fingerprints.add(dedup_key)
        self.api_calls += 1
        self.last_input_tokens = max(0, input_tokens)
        self.last_cached_tokens = max(0, cached_tokens)
        self.total_input_tokens += max(0, input_tokens)
        self.total_cached_tokens += max(0, cached_tokens)
        self.total_output_tokens += max(0, output_tokens)
        return True

    def record_codex_rpc_usage(self, turn_id: str, payload: dict[str, Any]) -> bool:
        last = payload.get("last") or {}
        total = payload.get("total") or {}
        eff_in, cached, out = compute_openai_context_tokens(last)
        tot_in = int(total.get("inputTokens") or total.get("input_tokens") or 0)
        tot_out = int(total.get("outputTokens") or total.get("output_tokens") or 0)
        fp = (hash(turn_id), tot_in, tot_out)
        if fp in self._seen_fingerprints:
            return False
        self._seen_fingerprints.add(fp)
        self.api_calls += 1
        self.last_input_tokens = eff_in
        self.last_cached_tokens = cached
        if tot_in > 0:
            self.total_input_tokens = max(self.total_input_tokens, tot_in)
            self.total_cached_tokens = max(
                self.total_cached_tokens,
                int(total.get("cachedInputTokens") or total.get("cached_tokens") or 0),
            )
            self.total_output_tokens = max(self.total_output_tokens, tot_out)
        else:
            self.total_input_tokens += eff_in
            self.total_cached_tokens += cached
            self.total_output_tokens += out
        return True

    def hit_idle_prerotate(self, t: HandoffThresholds) -> str | None:
        t = t.normalized()
        if self.api_calls >= t.idle_prerotate_calls:
            return f"idle(calls={self.api_calls}/{t.idle_prerotate_calls})"
        if self.last_input_tokens >= t.idle_prerotate_tokens:
            return f"idle(ctx={self.last_input_tokens // 1000}K/{t.idle_prerotate_tokens // 1000}K)"
        return None

    def hit_soft_limit(self, t: HandoffThresholds) -> str | None:
        t = t.normalized()
        if self.api_calls >= t.soft_calls:
            return f"soft(calls={self.api_calls}/{t.soft_calls})"
        if self.last_input_tokens >= t.soft_tokens:
            return f"soft(ctx={self.last_input_tokens // 1000}K/{t.soft_tokens // 1000}K)"
        return None

    def hit_hard_limit(self, t: HandoffThresholds) -> str | None:
        t = t.normalized()
        if self.api_calls >= t.hard_calls:
            return f"hard(calls={self.api_calls}/{t.hard_calls})"
        if self.last_input_tokens >= t.hard_tokens:
            return f"hard(ctx={self.last_input_tokens // 1000}K/{t.hard_tokens // 1000}K)"
        return None

    def can_spend_extra_summary_call(self, t: HandoffThresholds) -> bool:
        t = t.normalized()
        return self.api_calls < t.no_extra_call_calls and self.last_input_tokens < t.no_extra_call_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_index": self.part_index,
            "thread_id": self.thread_id,
            "engine": self.engine,
            "user_turns": self.user_turns,
            "api_calls": self.api_calls,
            "last_input_tokens": self.last_input_tokens,
            "last_cached_tokens": self.last_cached_tokens,
            "total_input_tokens": self.total_input_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_output_tokens": self.total_output_tokens,
            "redacted_count": self.redacted_count,
            "cache_hit_rate": self.cache_hit_rate,
        }
