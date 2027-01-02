"""Unified Tri-Engine (Codex + Claude Code + OpenCode) Seamless Orchestrator for MCP, ACP, and headless execution.

Automatically provisions 100% isolated ~/.seam/codex_home, ~/.seam/claude_home, or ~/.seam/opencode_home
+ local loopback DLP proxy, tracks exact call/token watermarks, performs lossless in-memory Part rollover
(up to max_auto_rollovers), recovers from Pirten HTTP 400 blocks, and emits uniform streaming hooks.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .claude_runner import ClaudeStreamRunner
from .config import (
    thresholds_for,
    SeamSessionConfig,
    discover_claude_binary,
    discover_codex_binary,
    discover_gemini_binary,
    summarize_shell_command,
)
from .opencode_runner import OpenCodeRunner
from .handoff import (
    HandoffPacket,
    build_continuation_prompt,
    build_hard_stop_prompt,
    build_idle_snapshot_prompt,
    build_invisible_rollover_instructions,
    build_soft_handoff_steer,
    build_visible_continuation_phrase,
    extract_or_synthesize_handoff,
    render_sanitized_transcript,
)
from .isolation import (
    SeamCredentials,
    atomic_write_text,
    build_isolated_env,
    load_credentials,
    provision_claude_home,
    provision_codex_home,
    opencode_home,
    provision_opencode,
)
from .metrics import (
    PartMetrics,
    compute_anthropic_context_tokens,
    detect_upstream_limit_reason,
)
from .proxy import SeamLoopbackProxy
from .redact import redact_secrets
from .rpc_client import CodexAppServerClient, CodexRpcError
from .store import SessionStore, adopt_legacy_session, find_session_globally


@dataclass
class OrchestratorHooks:
    on_text_delta: Callable[[str], None] | None = None
    on_tool_event: Callable[[str, str, dict[str, Any]], None] | None = None
    on_status: Callable[[dict[str, Any]], None] | None = None
    on_notice: Callable[[str, str], None] | None = None
    on_rollover: Callable[[int, int, str], None] | None = None


@dataclass
class _CodexTurnState:
    turn_id: str = "pending"
    text_chunks: list[str] = field(default_factory=list)
    final_text: str = ""
    status: str = "running"
    error: str | None = None
    upstream_limit_reason: str | None = None
    soft_steer_sent: bool = False
    hard_stop_sent: bool = False
    trigger_reason: str = ""
    done: asyncio.Event = field(default_factory=asyncio.Event)


class DualEngineOrchestrator:
    """Drives either Codex (`app-server`) or Claude Code (`stream-json`) behind one uniform seamless API."""

    def __init__(
        self,
        config: SeamSessionConfig,
        *,
        hooks: OrchestratorHooks | None = None,
        creds: SeamCredentials | None = None,
        use_proxy: bool | None = None,
    ) -> None:
        self.config = config
        self._custom_thresholds = config.thresholds is not None
        self.config.thresholds = (config.thresholds or thresholds_for(config.engine)).normalized()
        self.hooks = hooks or OrchestratorHooks()
        self.creds = creds or load_credentials(config.seam_home)
        # Skip loopback proxy automatically when custom mock commands are supplied in offline tests
        if use_proxy is None:
            self._use_proxy = not (
                (config.engine == "codex" and config.codex_cmd is not None)
                or (config.engine == "claude" and config.claude_cmd is not None)
            )
        else:
            self._use_proxy = use_proxy

        self.proxy: SeamLoopbackProxy | None = None
        self.store = SessionStore(
            cwd=config.cwd,
            engine=config.engine,
            seam_home=config.seam_home,
            lazy=True,
        )
        self.session_title: str = config.session_title or "新会话"
        self.stage: str = "draft"
        self.metrics: PartMetrics | None = None
        self.pending_handoff: HandoffPacket | None = None
        self.last_handoff: HandoffPacket | None = None
        self.last_user_prompt: str = ""
        self.last_assistant_reply: str = ""

        self._codex: CodexAppServerClient | None = None
        self._claude: ClaudeStreamRunner | None = None
        self._gemini: OpenCodeRunner | None = None
        self._codex_turn: _CodexTurnState | None = None
        self._turn_lock = asyncio.Lock()
        self._auto_rollovers_used: int = 0
        self._consecutive_error_recoveries: int = 0
        self._part_commands: list[dict[str, Any]] = []
        self._part_file_changes: list[dict[str, Any]] = []
        self._part_interjections: list[str] = []
        self._part_entries: list[dict[str, str]] = []
        self._part_last_agent_text: str = ""
        self._claude_soft_sent: bool = False
        self._claude_hard_sent: bool = False
        self._claude_trigger_reason: str = ""
        self._started: bool = False
        self._isolated_env: dict[str, str] | None = None
        self._engine_home: Path | None = None

    def _emit_status(self) -> None:
        if self.hooks.on_status:
            try:
                self.hooks.on_status(self.status_summary())
            except Exception:
                pass

    def _emit_notice(self, level: str, text: str) -> None:
        if self.hooks.on_notice:
            try:
                self.hooks.on_notice(level, text)
            except Exception:
                pass

    def _emit_rollover(self, old_part: int, new_part: int, reason: str) -> None:
        if self.hooks.on_rollover:
            try:
                self.hooks.on_rollover(old_part, new_part, reason)
            except Exception:
                pass

    def _sanitize_outbound_text(self, text: str) -> str:
        if not self.config.dlp_guard or not text:
            return text
        cleaned, hits = redact_secrets(text)
        if hits:
            self._emit_notice("info", f"已自动脱敏发送内容中的敏感片段（{', '.join(hits[:4])}）")
            return cleaned
        return text

    def set_dlp_guard(self, enabled: bool) -> None:
        self.config.dlp_guard = bool(enabled)
        if self.proxy is not None:
            self.proxy.set_dlp_guard(self.config.dlp_guard)
        self._emit_status()

    def set_goal(self, *, enabled: bool, pinned_goal: str | None = None) -> None:
        self.config.goal_enabled = bool(enabled)
        if pinned_goal is not None:
            self.config.pinned_goal = pinned_goal.strip()
        if self.store._materialized:
            self.store.update_metadata(
                goal_enabled=self.config.goal_enabled,
                pinned_goal=self.config.pinned_goal,
            )
        self._emit_status()

    def _active_pinned_goal(self) -> str | None:
        if self.config.goal_enabled and self.config.pinned_goal.strip():
            return self.config.pinned_goal.strip()
        return None

    async def start(
        self,
        *,
        resume: bool = False,
        resume_session_id: str | None = None,
        resume_part: int | None = None,
    ) -> dict[str, Any]:
        if self._started:
            return self.status_summary()

        proxy_port = 0
        if self._use_proxy:
            self.proxy = SeamLoopbackProxy(
                self.creds,
                dlp_guard=self.config.dlp_guard,
                on_redact=lambda hits: self._on_proxy_redact(hits),
                on_upstream_error=lambda code, txt, reason: self._on_proxy_error(code, txt, reason),
                on_model_observed=lambda m, e: self._on_proxy_model(m, e),
            )
            proxy_port = await self.proxy.start()

        # Resolve resumed session BEFORE provisioning engine process so engine matches resumed session
        if resume or resume_session_id:
            target_meta: dict[str, Any] | None = None
            req_part = resume_part
            if resume_session_id:
                target_meta, parsed_part = find_session_globally(
                    resume_session_id,
                    seam_home=self.config.seam_home,
                    preferred_cwd=self.config.cwd,
                )
                if req_part is None:
                    req_part = parsed_part
            if target_meta is not None:
                if target_meta.get("legacy"):
                    adopt_legacy_session(target_meta, self.config.seam_home)
                eng = target_meta.get("engine")
                if eng in ("codex", "claude", "gemini"):
                    self.config.engine = eng  # type: ignore[assignment]
                tcwd = target_meta.get("cwd")
                if tcwd and Path(tcwd).is_dir():
                    self.config.cwd = Path(tcwd).resolve()
                self.store = SessionStore(
                    cwd=self.config.cwd,
                    engine=self.config.engine,
                    seam_home=self.config.seam_home,
                    session_id=str(target_meta["session_id"]),
                    lazy=False,
                )
                self.session_title = str(target_meta.get("title") or self.session_title)
                await self._provision_engine(proxy_port)
                self._started = True
                return await self._attach_resumed_session(resume_part=req_part)

        await self._provision_engine(proxy_port)
        self._started = True
        self.stage = "draft"
        self._emit_status()
        return {"resumed": False, "session_id": self.store.session_id, "engine": self.config.engine}

    async def _provision_engine(self, proxy_port: int) -> None:
        if self.proxy:
            self.proxy.engine = self.config.engine
        if self.config.engine == "codex":
            if self._use_proxy:
                assert self.proxy is not None
                parts = self.store.load_state().get("parts", [])
                ch, extra_env = provision_codex_home(
                    lane_id=self.store.session_id,
                    child_path=self.proxy.new_codex_child_path(),
                    resume_thread=parts[-1].get("thread_id") if parts else None,
                    proxy_port=proxy_port,
                    creds=self.creds,
                    seam_home=self.config.seam_home,
                    trust_cwd=self.config.cwd,
                    disable_auto_compact=self.config.disable_auto_compact,
                    model_override=self.config.model,
                    effort_override=self.config.effort,
                )
                self._engine_home = ch
                self._isolated_env = build_isolated_env(extra_env)
            cmd = self.config.codex_cmd
            if cmd is None:
                bin_info = discover_codex_binary()
                if not bin_info.executable:
                    raise RuntimeError("未找到本机 codex 可执行文件。")
                cmd = [bin_info.executable, "app-server", "--stdio"]
                if self._use_proxy and proxy_port:
                    cmd.extend(
                        ["-c", f"model_providers.seam.base_url={json.dumps(f'http://127.0.0.1:{proxy_port}/v1')}"]
                    )
                if self.config.disable_auto_compact:
                    cmd.extend(["-c", "model_auto_compact_token_limit=9999999"])
            self._codex = CodexAppServerClient(
                cmd,
                self.config.cwd,
                env=self._isolated_env,
                on_notification=self._on_codex_notification,
            )
            await self._codex.start()
        elif self.config.engine == "claude":
            if self._use_proxy:
                clh, extra_env = provision_claude_home(
                    proxy_port=proxy_port,
                    creds=self.creds,
                    seam_home=self.config.seam_home,
                    trust_cwd=self.config.cwd,
                    disable_auto_compact=self.config.disable_auto_compact,
                    model_override=self.config.model,
                    effort_override=self.config.effort or self.creds.claude_effort,
                )
                self._engine_home = clh
                self._isolated_env = build_isolated_env(extra_env)
        else:
            binary = discover_gemini_binary(self.config.seam_home)
            if not binary.executable:
                await self.close()
                raise RuntimeError(binary.source)
            if not self.proxy:
                raise RuntimeError("OpenCode 需要 Seam 本地代理")
            self._opencode_exe = binary.executable
            self.config.cwd = self.config.cwd.resolve()
            self._engine_home = self.config.seam_home / "opencode_home" / self.store.session_id
            if not self._custom_thresholds:
                self.config.thresholds = thresholds_for("gemini")
            self.proxy.engine = "gemini"
            self.proxy.on_telemetry = self._on_opencode_telemetry

    def _on_opencode_telemetry(self, t) -> None:
        if not self.metrics or not self._gemini:
            return
        if t.in_flight and not self._gemini.session_id and self._gemini.sync():
            self.metrics.thread_id = self._gemini.session_id
            self._persist_current_part(status="active")

    def _on_proxy_model(self, model: str | None, effort: str | None) -> None:
        changed = False
        if model and model != self.config.model:
            self.config.model = model
            changed = True
        if effort and effort != self.config.effort:
            self.config.effort = effort
            changed = True
        if changed and self.store._materialized:
            self.store.update_metadata(model=self.config.model, effort=self.config.effort)

    def _open_opencode(self, part: int, session: str = "") -> OpenCodeRunner:
        cfg = self.config
        root = opencode_home(cfg.seam_home, self.store.session_id, part)
        model = cfg.model or self.creds.gemini_model
        rules = build_invisible_rollover_instructions(
            self.pending_handoff or self.last_handoff, pinned_goal=self._active_pinned_goal(), dlp_guard=cfg.dlp_guard,
        )
        env = provision_opencode(root, cfg.cwd, self.proxy.port, model, rules, resume=bool(session))
        return OpenCodeRunner(self._opencode_exe, model, cfg.cwd, root, env, self._on_gemini_event, session)

    def _build_claude_cmd(self, *, resume_session_id: str | None = None) -> list[str]:
        if self.config.claude_cmd is not None:
            cmd = list(self.config.claude_cmd)
            if resume_session_id:
                cmd.extend(["--resume", resume_session_id])
            return cmd
        bin_info = discover_claude_binary()
        if not bin_info.executable:
            raise RuntimeError("未找到本机 claude 可执行文件。")
        cmd = [
            bin_info.executable,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
        ]
        model = self.config.model or self.creds.claude_model
        if model:
            cmd.extend(["--model", model])
        effort = self.config.effort or self.creds.claude_effort or "max"
        if effort in ("low", "medium", "high", "xhigh", "max"):
            cmd.extend(["--effort", effort])
        if self.config.dlp_guard or self._active_pinned_goal():
            instr = build_invisible_rollover_instructions(
                pinned_goal=self._active_pinned_goal(),
                dlp_guard=self.config.dlp_guard,
            )
            if instr:
                if self.store._materialized:
                    sys_f = self.store.write_system_prompt_file(
                        self.metrics.part_index if self.metrics else 1, instr
                    )
                else:
                    tmp_dir = self.config.seam_home / "tmp_prompts"
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    sys_f = tmp_dir / f"orch-claude-{uuid.uuid4().hex[:8]}.txt"
                    atomic_write_text(sys_f, instr)
                cmd.extend(["--append-system-prompt-file", str(sys_f)])
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        return cmd

    def _on_proxy_redact(self, hits: list[str]) -> None:
        if self.metrics is not None:
            self.metrics.redacted_count += len(hits)
        self._emit_status()

    def _on_proxy_error(self, status_code: int, body_text: str, limit_reason: str | None) -> None:
        if limit_reason and self._codex_turn is not None:
            self._codex_turn.upstream_limit_reason = limit_reason

    async def _attach_resumed_session(self, *, resume_part: int | None = None) -> dict[str, Any]:
        st = self.store.load_state()
        self.store.claim_ownership()
        self.session_title = str(st.get("title") or self.session_title)
        saved_parts = [p for p in (st.get("parts") or []) if isinstance(p, dict)]
        self.last_handoff = self.store.load_latest_handoff()
        self.pending_handoff = None

        if saved_parts:
            latest = saved_parts[-1]
            latest_idx = int(latest.get("part_index") or len(saved_parts))
            if resume_part is not None and resume_part != latest_idx:
                pkt = self.store.load_handoff_for_part(resume_part) or self.last_handoff
                self.pending_handoff = pkt
                await self._start_new_part(latest_idx + 1, reason=f"branch_from_part_{resume_part}")
                return {
                    "resumed": True,
                    "session_id": self.store.session_id,
                    "engine": self.config.engine,
                    "part_index": latest_idx + 1,
                    "branched_from_part": resume_part,
                    "carried_handoff": self.pending_handoff is not None,
                }
            if latest.get("status") == "active" and latest.get("thread_id"):
                tid = str(latest["thread_id"])
                if self.config.engine == "codex" and self._codex is not None:
                    try:
                        await self._codex.request(
                            "thread/resume", {"threadId": tid, "cwd": str(self.config.cwd)}, timeout=20.0
                        )
                        self.metrics = PartMetrics(
                            part_index=latest_idx,
                            thread_id=tid,
                            engine="codex",
                            user_turns=int(latest.get("user_turns") or 0),
                            api_calls=int(latest.get("api_calls") or 0),
                            last_input_tokens=int(latest.get("last_input_tokens") or 0),
                            last_cached_tokens=int(latest.get("last_cached_tokens") or 0),
                            total_input_tokens=int(latest.get("total_input_tokens") or 0),
                            total_cached_tokens=int(latest.get("total_cached_tokens") or 0),
                            total_output_tokens=int(latest.get("total_output_tokens") or 0),
                        )
                        if self.proxy:
                            for key in ("child_calls", "child_input_tokens", "child_output_tokens"):
                                setattr(self.proxy.telemetry, key, int(latest.get(key) or 0))
                        if self.metrics.api_calls == 0 and latest_idx > 1:
                            self.pending_handoff = (
                                self.store.load_handoff_for_part(latest_idx - 1) or self.last_handoff
                            )
                        self.stage = "idle"
                        self._emit_status()
                        return {
                            "resumed": True,
                            "session_id": self.store.session_id,
                            "engine": "codex",
                            "part_index": latest_idx,
                            "carried_handoff": self.pending_handoff is not None,
                        }
                    except Exception:
                        pass
                elif self.config.engine == "claude":
                    self._claude = ClaudeStreamRunner(
                        self._build_claude_cmd(resume_session_id=tid),
                        self.config.cwd,
                        env=self._isolated_env,
                        on_event=self._on_claude_event,
                    )
                    self._claude.session_id = tid
                    await self._claude.start()
                    self.metrics = PartMetrics(
                        part_index=latest_idx,
                        thread_id=tid,
                        engine="claude",
                        user_turns=int(latest.get("user_turns") or 0),
                        api_calls=int(latest.get("api_calls") or 0),
                        last_input_tokens=int(latest.get("last_input_tokens") or 0),
                        last_cached_tokens=int(latest.get("last_cached_tokens") or 0),
                    )
                    self.stage = "idle"
                    self._emit_status()
                    return {
                        "resumed": True,
                        "session_id": self.store.session_id,
                        "engine": "claude",
                        "part_index": latest_idx,
                        "carried_handoff": False,
                    }
                elif self.config.engine == "gemini":
                    self.config.model = self.config.model or st.get("model")
                    if not self.config.pinned_goal and st.get("goal_enabled"):
                        self.config.goal_enabled = True
                        self.config.pinned_goal = st.get("pinned_goal", "")
                    self._gemini = self._open_opencode(latest_idx, tid)
                    self.metrics = PartMetrics(part_index=latest_idx, thread_id=tid, engine="gemini",
                                               user_turns=self._gemini.summary.total_user_turns)
                    for key in ("api_calls", "last_input_tokens", "last_cached_tokens", "total_input_tokens",
                                "total_cached_tokens", "total_output_tokens"):
                        setattr(self.metrics, key, int(latest.get(key) or 0))
                        setattr(self.proxy.telemetry, key, getattr(self.metrics, key))
                    self.stage = "idle"
                    self._emit_status()
                    return {
                        "resumed": True,
                        "session_id": self.store.session_id,
                        "engine": "gemini",
                        "part_index": latest_idx,
                        "carried_handoff": False,
                    }

            self.pending_handoff = self.store.load_handoff_for_part(latest_idx) or self.last_handoff
            await self._start_new_part(latest_idx + 1, reason="resume")
            return {
                "resumed": True,
                "session_id": self.store.session_id,
                "engine": self.config.engine,
                "part_index": latest_idx + 1,
                "carried_handoff": self.pending_handoff is not None,
            }

        await self._start_new_part(1, reason="resume_empty")
        return {"resumed": True, "session_id": self.store.session_id, "engine": self.config.engine, "part_index": 1}

    async def _ensure_part_started(self, reason: str = "first_message") -> None:
        if self.metrics is not None:
            return
        await self._start_new_part(1, reason=reason)

    async def _start_new_part(self, part_index: int, *, reason: str) -> None:
        if self.proxy is not None:
            self.proxy.reset_part_telemetry()

        if self.config.engine == "codex":
            assert self._codex is not None
            params: dict[str, Any] = {"cwd": str(self.config.cwd), "ephemeral": False}
            if self.config.sandbox != "inherit":
                params["sandbox"] = self.config.sandbox
            if self.config.approval_policy != "inherit":
                params["approvalPolicy"] = self.config.approval_policy
            if self.config.model:
                params["model"] = self.config.model
            if self.config.dlp_guard or self._active_pinned_goal():
                instr = build_invisible_rollover_instructions(
                    pinned_goal=self._active_pinned_goal(),
                    dlp_guard=self.config.dlp_guard,
                )
                if instr:
                    params["developerInstructions"] = instr
            resp = await self._codex.request("thread/start", params, timeout=30.0)
            thread_id = str(resp["thread"]["id"])
        elif self.config.engine == "claude":
            if self._claude is not None:
                await self._claude.close()
            self._claude = ClaudeStreamRunner(
                self._build_claude_cmd(),
                self.config.cwd,
                env=self._isolated_env,
                on_event=self._on_claude_event,
            )
            await self._claude.start()
            thread_id = self._claude.session_id or f"cc_part_{part_index}_{int(time.time())}"
        else:
            if self._gemini is not None:
                await self._gemini.close()
            self._gemini = self._open_opencode(part_index)
            thread_id = ""

        self.metrics = PartMetrics(part_index=part_index, thread_id=thread_id, engine=self.config.engine)
        self._part_commands = []
        self._part_file_changes = []
        self._part_interjections = []
        self._part_entries = []
        self._part_last_agent_text = ""
        self._claude_soft_sent = False
        self._claude_hard_sent = False
        self._claude_trigger_reason = ""
        self.stage = "idle"
        self._persist_current_part(status="active", reason=reason)
        if self._gemini:
            self.store.update_metadata(model=self.config.model or self.creds.gemini_model,
                                       goal_enabled=self.config.goal_enabled, pinned_goal=self.config.pinned_goal)
        self._emit_status()

    def _persist_current_part(self, *, status: str, reason: str | None = None) -> None:
        if self.metrics is None:
            return
        rec = self.metrics.to_dict()
        if self.proxy and self.config.engine == "codex":
            t = self.proxy.telemetry
            rec.update(child_calls=t.child_calls, child_input_tokens=t.child_input_tokens,
                       child_output_tokens=t.child_output_tokens)
        if self._gemini and (summary := self._gemini.summary):
            rec.update(assistant_replies=summary.assistant_replies, tool_calls=summary.tool_calls,
                       interrupted=summary.interrupted)
        rec["status"] = status
        if reason:
            rec["reason"] = reason
        self.store.record_part(rec)

    def _continuation_prompt(self, packet: HandoffPacket, **options: Any) -> str:
        if self.config.engine != "gemini":
            return build_continuation_prompt(packet, **options)
        # The full card, pinned goal and rules are already in this part's instructions.
        opening = options.get("user_request") or build_visible_continuation_phrase(packet)
        return "\n".join([opening, *(options.get("latest_interjections") or [])])

    async def send_user_message(self, text: str) -> dict[str, Any]:
        clean = self._sanitize_outbound_text(text.strip())
        if not clean:
            return {"skipped": True}
        async with self._turn_lock:
            await self._ensure_part_started("first_message")
            assert self.metrics is not None
            self._auto_rollovers_used = 0
            self._consecutive_error_recoveries = 0
            self.last_user_prompt = clean
            self.session_title = self.store.set_title(clean, only_if_default=True)
            self.store.append_timeline("user", self.metrics.part_index, clean)
            self._part_entries.append({"role": "user", "text": clean})

            idle_reason = self.metrics.hit_idle_prerotate(self.config.thresholds)
            if self.stage == "idle" and self.metrics.api_calls > 0 and idle_reason:
                pkt = await self._snapshot_idle_part(reason=idle_reason)
                old_p = self.metrics.part_index
                await self._start_new_part(old_p + 1, reason=idle_reason)
                self._emit_rollover(old_p, self.metrics.part_index, idle_reason)
                prompt = self._continuation_prompt(
                    pkt,
                    user_request=clean,
                    is_auto_rollover=False,
                    pinned_goal=self._active_pinned_goal(),
                )
                return await self._run_turn_loop(prompt, original_user_text=clean, is_auto_continue=False)

            return await self._run_turn_loop(clean, original_user_text=clean, is_auto_continue=False)

    async def steer_live(self, text: str) -> dict[str, Any]:
        clean = self._sanitize_outbound_text(text.strip())
        if not clean or self.metrics is None:
            return {"steered": False}
        self._auto_rollovers_used = 0
        self._consecutive_error_recoveries = 0
        self._part_interjections.append(clean)
        self.store.append_timeline("user", self.metrics.part_index, clean, meta={"mode": "steer"})
        if self.config.engine == "codex" and self._codex is not None and self._codex_turn is not None:
            if not self._codex_turn.done.is_set() and self._codex_turn.turn_id != "pending":
                try:
                    await self._codex.request(
                        "turn/steer",
                        {
                            "threadId": self.metrics.thread_id,
                            "expectedTurnId": self._codex_turn.turn_id,
                            "input": [{"type": "text", "text": clean}],
                        },
                        timeout=15.0,
                    )
                    return {"steered": True}
                except CodexRpcError:
                    return {"steered": False}
        elif self.config.engine == "claude" and self._claude is not None:
            ok = await self._claude.steer(clean)
            return {"steered": ok}
        return {"steered": False}

    async def interrupt(self) -> bool:
        if self.config.engine == "codex" and self._codex is not None and self._codex_turn is not None:
            if self.metrics and self._codex_turn.turn_id != "pending":
                try:
                    await self._codex.request(
                        "turn/interrupt",
                        {"threadId": self.metrics.thread_id, "turnId": self._codex_turn.turn_id},
                        timeout=10.0,
                    )
                    return True
                except Exception:
                    return False
        elif self.config.engine == "claude" and self._claude is not None:
            await self._claude.interrupt()
            return True
        elif self.config.engine == "gemini" and self._gemini is not None:
            await self._gemini.close()
            return True
        return False

    async def manual_new_part(self, next_prompt: str = "") -> dict[str, Any]:
        async with self._turn_lock:
            await self._ensure_part_started("manual")
            assert self.metrics is not None
            old_p = self.metrics.part_index
            pkt: HandoffPacket | None = None
            if self.metrics.api_calls > 0:
                pkt = await self._snapshot_idle_part(reason="manual_new_part", status="manual")
            else:
                self._persist_current_part(status="archived")
            await self._start_new_part(old_p + 1, reason="manual_new_part")
            self._emit_rollover(old_p, self.metrics.part_index, "manual_new_part")
            if next_prompt.strip():
                clean_next = self._sanitize_outbound_text(next_prompt.strip())
                self.last_user_prompt = clean_next
                self.store.append_timeline("user", self.metrics.part_index, clean_next)
                prompt = (
                    self._continuation_prompt(pkt, user_request=clean_next, is_auto_rollover=False)
                    if pkt is not None
                    else clean_next
                )
                return await self._run_turn_loop(prompt, original_user_text=clean_next, is_auto_continue=False)
            self.pending_handoff = pkt
            return {"part_index": self.metrics.part_index, "thread_id": self.metrics.thread_id}

    async def _run_turn_loop(
        self,
        prompt: str,
        *,
        original_user_text: str,
        is_auto_continue: bool,
    ) -> dict[str, Any]:
        assert self.metrics is not None
        effective_prompt = prompt
        if self.pending_handoff is not None and not is_auto_continue:
            effective_prompt = self._continuation_prompt(
                self.pending_handoff, user_request=prompt, is_auto_rollover=False
            )
            self.pending_handoff = None

        calls_before = self.metrics.api_calls
        self.metrics.user_turns += 1
        self.stage = "running"
        self._emit_status()

        if self.config.engine == "codex":
            res_status, final_text, err, soft_sent, hard_sent, trig = await self._run_codex_turn(effective_prompt)
        elif self.config.engine == "claude":
            res_status, final_text, err, soft_sent, hard_sent, trig = await self._run_claude_turn(effective_prompt)
        else:
            res_status, final_text, err, soft_sent, hard_sent, trig = await self._run_gemini_turn(effective_prompt)

        if final_text.strip():
            self._part_last_agent_text = final_text
            self.last_assistant_reply = final_text
            self._part_entries.append({"role": "assistant", "text": final_text})
            self.store.append_timeline("assistant", self.metrics.part_index, final_text)

        # Case 0: Upstream HTTP 400 limit / DLP / auth-header / no-compact -> export redacted transcript & rollover!
        limit_reason = detect_upstream_limit_reason(err) or (
            self.proxy.telemetry.last_limit_reason if self.proxy else None
        )
        if limit_reason and res_status == "failed":
            if self.metrics.api_calls <= 2:
                self._consecutive_error_recoveries += 1
            else:
                self._consecutive_error_recoveries = 0
            tpath = await self._export_transcript(limit_reason)
            pkt = self._save_handoff(
                status="error_recovery",
                reason=f"upstream_limit({limit_reason})",
                agent_text=final_text or self._part_last_agent_text,
                transcript_path=tpath,
            )
            self._persist_current_part(status="archived")
            if self._consecutive_error_recoveries >= 2:
                self.pending_handoff = pkt
                self.stage = "ready_to_rotate"
                self._emit_status()
                return {
                    "status": "circuit_breaker",
                    "part_index": self.metrics.part_index,
                    "final_text": final_text,
                    "error": limit_reason,
                }
            carry_req = (not is_auto_continue) and (self.metrics.api_calls == calls_before)
            return await self._auto_rollover_next(
                pkt,
                original_user_text=original_user_text,
                carry_user_request=carry_req,
                reason=limit_reason,
            )

        # Case 1: Soft or hard watermark rollover triggered mid-turn!
        if soft_sent or hard_sent:
            tpath = await self._export_transcript(trig or "rollover") if hard_sent else None
            pkt = self._save_handoff(
                status="hard_stop" if hard_sent else "clean",
                reason=trig or "watermark_rollover",
                agent_text=final_text or self._part_last_agent_text,
                transcript_path=tpath,
            )
            self._persist_current_part(status="archived")
            return await self._auto_rollover_next(
                pkt,
                original_user_text=original_user_text,
                carry_user_request=False,
                reason=trig or "watermark_rollover",
            )

        self.stage = "idle"
        self._persist_current_part(status="active")
        self._emit_status()
        return {
            "status": res_status,
            "part_index": self.metrics.part_index,
            "thread_id": self.metrics.thread_id,
            "engine": self.config.engine,
            "final_text": final_text,
            "error": err,
        }

    async def _auto_rollover_next(
        self,
        packet: HandoffPacket,
        *,
        original_user_text: str,
        carry_user_request: bool,
        reason: str,
    ) -> dict[str, Any]:
        assert self.metrics is not None
        old_p = self.metrics.part_index
        steers = list(self._part_interjections)
        if not self.config.auto_continue or (
            self.config.max_auto_rollovers >= 0 and self._auto_rollovers_used >= self.config.max_auto_rollovers
        ):
            self.pending_handoff = packet
            self.stage = "ready_to_rotate"
            self._emit_status()
            return {
                "status": "awaiting_user_after_rollover_cap",
                "part_index": old_p,
                "final_text": self.last_assistant_reply,
                "rollover_reason": reason,
            }

        self._auto_rollovers_used += 1
        await self._start_new_part(old_p + 1, reason=reason)
        self._emit_rollover(old_p, self.metrics.part_index, reason)
        cont = self._continuation_prompt(
            packet,
            user_request=original_user_text if carry_user_request else None,
            is_auto_rollover=not carry_user_request,
            latest_interjections=steers,
            pinned_goal=self._active_pinned_goal(),
        )
        return await self._run_turn_loop(cont, original_user_text=original_user_text, is_auto_continue=True)

    async def _snapshot_idle_part(self, *, reason: str, status: str = "idle_snapshot") -> HandoffPacket:
        assert self.metrics is not None
        agent_text = self._part_last_agent_text
        if self.metrics.can_spend_extra_summary_call(self.config.thresholds):
            snap_prompt = build_idle_snapshot_prompt(reason)
            try:
                if self.config.engine == "codex":
                    _, txt, _, _, _, _ = await self._run_codex_turn(snap_prompt, allow_watermarks=False)
                elif self.config.engine == "claude":
                    _, txt, _, _, _, _ = await self._run_claude_turn(snap_prompt, allow_watermarks=False)
                else:
                    _, txt, _, _, _, _ = await self._run_gemini_turn(snap_prompt, allow_watermarks=False)
                if txt.strip():
                    agent_text = txt
            except Exception:
                pass
        pkt = self._save_handoff(status=status, reason=reason, agent_text=agent_text)
        self._persist_current_part(status="archived")
        return pkt

    def _save_handoff(
        self,
        *,
        status: str,
        reason: str,
        agent_text: str,
        transcript_path: str | None = None,
    ) -> HandoffPacket:
        assert self.metrics is not None
        pkt = extract_or_synthesize_handoff(
            part_index=self.metrics.part_index,
            status=status,
            reason=reason,
            agent_text=agent_text,
            cwd=self.config.cwd,
            commands=self._part_commands,
            file_changes=self._part_file_changes,
            last_user_prompt=self.last_user_prompt,
            transcript_path=transcript_path,
            previous_handoff=self.last_handoff,
        )
        self.store.save_handoff(pkt)
        self.last_handoff = pkt
        return pkt

    async def _export_transcript(self, reason: str) -> str:
        assert self.metrics is not None
        entries = list(self._part_entries)
        if self.config.engine == "codex" and self._codex is not None:
            try:
                raw = await self._codex.request(
                    "thread/read", {"threadId": self.metrics.thread_id, "includeTurns": True}, timeout=12.0
                )
                turns = ((raw or {}).get("thread") or {}).get("turns") or []
                parsed: list[dict[str, str]] = []
                for t in turns:
                    for it in (t.get("items") or []):
                        itype = str(it.get("type") or "")
                        if itype == "userMessage":
                            parsed.append({"role": "user", "text": str(it.get("text") or "")})
                        elif itype == "agentMessage":
                            parsed.append({"role": "assistant", "text": str(it.get("text") or "")})
                        elif itype == "commandExecution":
                            parsed.append(
                                {
                                    "role": "tool",
                                    "text": f"{summarize_shell_command(str(it.get('command') or ''))} :: {str(it.get('aggregatedOutput') or '')[-300:]}",
                                }
                            )
                if parsed:
                    entries = parsed
            except Exception:
                pass
        md, _ = render_sanitized_transcript(
            part_index=self.metrics.part_index,
            engine=self.config.engine,
            thread_id=self.metrics.thread_id,
            reason=reason,
            entries=entries,
        )
        return str(self.store.save_transcript(self.metrics.part_index, md))

    # --- Codex app-server turn driver ---

    async def _run_codex_turn(
        self, prompt: str, *, allow_watermarks: bool = True
    ) -> tuple[str, str, str | None, bool, bool, str]:
        assert self._codex is not None and self.metrics is not None
        turn = _CodexTurnState()
        self._codex_turn = turn
        self._codex_allow_watermarks = allow_watermarks
        resp = await self._codex.request(
            "turn/start",
            {
                "threadId": self.metrics.thread_id,
                "input": [{"type": "text", "text": prompt}],
            },
            timeout=30.0,
        )
        turn.turn_id = str((resp or {}).get("turn", {}).get("id") or "pending")
        await turn.done.wait()
        self._codex_turn = None
        if turn.hard_stop_sent and self.metrics.can_spend_extra_summary_call(self.config.thresholds):
            _, summary_txt, _, _, _, _ = await self._run_codex_turn(
                build_hard_stop_prompt(turn.trigger_reason), allow_watermarks=False
            )
            if summary_txt.strip():
                turn.final_text = summary_txt
        return (
            turn.status,
            turn.final_text or "".join(turn.text_chunks),
            turn.error,
            turn.soft_steer_sent,
            turn.hard_stop_sent,
            turn.trigger_reason,
        )

    def _on_codex_notification(self, method: str, params: dict[str, Any]) -> None:
        turn = self._codex_turn
        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if turn is not None and delta:
                turn.text_chunks.append(delta)
            if self.hooks.on_text_delta and delta:
                self.hooks.on_text_delta(delta)
        elif method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "agentMessage" and turn is not None and item.get("text"):
                turn.final_text = str(item["text"])
            elif itype == "commandExecution":
                self._part_commands.append(
                    {"command": item.get("command"), "exit_code": item.get("exitCode")}
                )
                self._part_entries.append(
                    {
                        "role": "tool",
                        "text": f"{summarize_shell_command(str(item.get('command') or ''))} (exit={item.get('exitCode')})",
                    }
                )
                if self.hooks.on_tool_event:
                    self.hooks.on_tool_event("command", "completed", item)
            elif itype == "fileChange":
                self._part_file_changes.append(item)
                if self.hooks.on_tool_event:
                    self.hooks.on_tool_event("file_change", "completed", item)
        elif method == "thread/tokenUsage/updated" and self.metrics is not None:
            tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
            tid = str(params.get("turnId") or (turn.turn_id if turn else "t"))
            if self.metrics.record_codex_rpc_usage(tid, tu):
                self._persist_current_part(status="active")
                self._emit_status()
                if turn is not None and getattr(self, "_codex_allow_watermarks", True):
                    self._check_codex_watermarks(turn)
        elif method == "error" and turn is not None:
            err = params.get("error")
            err_str = json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err or "")
            turn.error = err_str
            turn.upstream_limit_reason = detect_upstream_limit_reason(err_str)
        elif method == "turn/completed" and turn is not None:
            t = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            turn.status = str(t.get("status") or "completed")
            if t.get("error") and not turn.error:
                turn.error = json.dumps(t["error"], ensure_ascii=False)
            turn.done.set()

    def _check_codex_watermarks(self, turn: _CodexTurnState) -> None:
        assert self.metrics is not None and self._codex is not None
        hard = self.metrics.hit_hard_limit(self.config.thresholds)
        if hard and not turn.hard_stop_sent and turn.turn_id != "pending":
            turn.hard_stop_sent = True
            turn.trigger_reason = hard
            self.stage = "hard_stopping"
            asyncio.create_task(
                self._codex.request(
                    "turn/interrupt",
                    {"threadId": self.metrics.thread_id, "turnId": turn.turn_id},
                    timeout=10.0,
                )
            )
            return
        soft = self.metrics.hit_soft_limit(self.config.thresholds)
        if soft and not turn.soft_steer_sent and turn.turn_id != "pending":
            turn.soft_steer_sent = True
            turn.trigger_reason = soft
            self.stage = "soft_wrapping"
            asyncio.create_task(
                self._codex.request(
                    "turn/steer",
                    {
                        "threadId": self.metrics.thread_id,
                        "expectedTurnId": turn.turn_id,
                        "input": [{"type": "text", "text": build_soft_handoff_steer(soft)}],
                    },
                    timeout=15.0,
                )
            )

    # --- Claude Code stream-json turn driver ---

    async def _run_claude_turn(
        self, prompt: str, *, allow_watermarks: bool = True
    ) -> tuple[str, str, str | None, bool, bool, str]:
        assert self._claude is not None and self.metrics is not None
        self._claude_allow_watermarks = allow_watermarks
        self._claude_soft_sent = False
        self._claude_hard_sent = False
        self._claude_trigger_reason = ""
        res = await self._claude.send_turn(prompt)
        if res.session_id:
            self.metrics.thread_id = res.session_id
        self._persist_current_part(status="active")
        self._emit_status()
        return (
            res.status,
            res.final_text,
            res.error,
            self._claude_soft_sent,
            self._claude_hard_sent,
            self._claude_trigger_reason,
        )

    def _on_claude_event(self, evt: dict[str, Any]) -> None:
        if self.metrics is None:
            return
        etype = str(evt.get("type") or "")
        if evt.get("session_id"):
            self.metrics.thread_id = str(evt["session_id"])
        if etype == "assistant":
            msg = evt.get("message") if isinstance(evt.get("message"), dict) else {}
            usage = msg.get("usage")
            if isinstance(usage, dict):
                eff_in, cached, out = compute_anthropic_context_tokens(usage)
                self.metrics.record_call(input_tokens=eff_in, cached_tokens=cached, output_tokens=out)
                self._persist_current_part(status="active")
                self._emit_status()
                if getattr(self, "_claude_allow_watermarks", True) and self._claude is not None:
                    hard = self.metrics.hit_hard_limit(self.config.thresholds)
                    if hard and not self._claude_hard_sent:
                        self._claude_hard_sent = True
                        self._claude_trigger_reason = hard
                        asyncio.create_task(self._claude.interrupt())
                    else:
                        soft = self.metrics.hit_soft_limit(self.config.thresholds)
                        if soft and not self._claude_soft_sent:
                            self._claude_soft_sent = True
                            self._claude_trigger_reason = soft
                            asyncio.create_task(self._claude.steer(build_soft_handoff_steer(soft)))
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text") and self.hooks.on_text_delta:
                        self.hooks.on_text_delta(str(block["text"]))
                    elif block.get("type") == "tool_use":
                        self._part_commands.append({"command": str(block.get("name")), "exit_code": 0})
                        self._part_entries.append(
                            {"role": "tool", "text": f"{block.get('name')}({str(block.get('input'))[:180]})"}
                        )
                        if self.hooks.on_tool_event:
                            self.hooks.on_tool_event(str(block.get("name") or "tool"), "started", block)

    async def _run_gemini_turn(
        self, prompt: str, *, allow_watermarks: bool = True
    ) -> tuple[str, str, str | None, bool, bool, str]:
        assert self._gemini and self.metrics and self.proxy
        limits = self.config.thresholds
        paused = False

        def before_request() -> str:
            # A headless tool loop has no interactive prompt. Stop only at the next
            # request boundary, before spending another call or cutting a live stream.
            nonlocal paused
            t = self.proxy.telemetry
            paused = t.api_calls >= limits.soft_calls or t.last_input_tokens >= limits.soft_tokens
            if paused:
                return "等待本段交接"
            return previous_reservation() if previous_reservation else ""

        previous_reservation = self.proxy.reserve_request
        if allow_watermarks:
            self.proxy.reserve_request = before_request
        try:
            status, text, error = await self._gemini.send_turn(prompt)
        finally:
            self.proxy.reserve_request = previous_reservation

        summary = self._gemini.summary
        if summary:
            self.metrics.thread_id = self._gemini.session_id
            self.metrics.user_turns = summary.total_user_turns
            self._part_commands = summary.recent_commands
            self._part_file_changes = [{"changes": summary.touched_files}]
        self._persist_current_part(status="active")
        self._emit_status()
        hard = self.metrics.hit_hard_limit(limits)
        reason = hard or self.metrics.hit_soft_limit(limits)
        if not (allow_watermarks and reason and summary and (paused or status == "completed")):
            return status, text, error, False, False, ""
        if self.metrics.can_spend_extra_summary_call(limits) and not summary.has_handoff_packet:
            status, text, error, *_ = await self._run_gemini_turn(build_idle_snapshot_prompt(reason), allow_watermarks=False)
            if status != "completed":
                return status, text, error, False, False, ""
        return "completed", text, None, not hard, bool(hard), reason

    def _on_gemini_event(self, event: dict[str, Any]) -> None:
        part = event.get("part") or {}
        kind = event.get("type")
        if kind == "text" and self.hooks.on_text_delta:
            self.hooks.on_text_delta(part.get("text", ""))
        elif kind == "tool_use":
            name = part["tool"]
            self._part_entries.append({"role": "tool", "text": f"{name}({str(part['state'].get('input'))[:180]})"})
            if self.hooks.on_tool_event:
                self.hooks.on_tool_event(name, "completed", part)
        elif kind == "step_finish" and self.metrics:
            tokens = part["tokens"]
            cached = tokens["cache"]["read"]
            self.metrics.record_call(input_tokens=tokens["input"] + cached, cached_tokens=cached,
                                     output_tokens=tokens["output"] + tokens.get("reasoning", 0))
            self._persist_current_part(status="active")
            self._emit_status()

    def status_summary(self) -> dict[str, Any]:
        proxy_t = self.proxy.telemetry.to_dict() if self.proxy else None
        return {
            "session_id": self.store.session_id,
            "engine": self.config.engine,
            "title": self.session_title,
            "cwd": str(self.config.cwd),
            "stage": self.stage,
            "dlp_guard": self.config.dlp_guard,
            "goal_enabled": self.config.goal_enabled,
            "pinned_goal": self.config.pinned_goal,
            "auto_continue": self.config.auto_continue,
            "auto_rollovers_used": self._auto_rollovers_used,
            "max_auto_rollovers": self.config.max_auto_rollovers,
            "metrics": self.metrics.to_dict() if self.metrics else None,
            "proxy": proxy_t,
            "thresholds": {
                "soft_calls": self.config.thresholds.soft_calls,
                "soft_tokens": self.config.thresholds.soft_tokens,
                "hard_calls": self.config.thresholds.hard_calls,
                "hard_tokens": self.config.thresholds.hard_tokens,
            },
        }

    async def close(self) -> None:
        if self.metrics is not None:
            self._persist_current_part(
                status="archived" if self.stage == "ready_to_rotate" else "active"
            )
        self.store.release_ownership()
        self.store.cleanup_if_empty()
        if self._codex is not None:
            await self._codex.close()
            self._codex = None
        if self._claude is not None:
            await self._claude.close()
            self._claude = None
        if self._gemini is not None:
            await self._gemini.close()
            self._gemini = None
        if self.proxy is not None:
            await self.proxy.stop()
            self.proxy = None
        self._started = False
