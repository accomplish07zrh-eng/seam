"""Python supervisor bridging Loopback DLP Proxy + Native JSONL Watcher + Double-Buffered Split Host IPC.

v0.1.4 capabilities:
- Tri-engine 100% isolated native terminal host (Codex + Claude Code + OpenCode).
- Bulletproof `guard_two_turns` barrier (waits for the 2nd turn to actually run and settle before rolling over).
- Real human turns automatically reset `auto_used` consecutive rollover counter.
- Cached `recent_sessions` list (no 2Hz full disk/Win32 OpenProcess polling).
- Per-session live model & reasoning effort inheritance without first-turn sidebar overwrite races.
- Claude `--append-system-prompt-file` + OpenCode instructions file (zero Windows argv limit risk).
- Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) preventing orphan ConPTY child processes.
"""

from __future__ import annotations

import asyncio
import json
import random
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .config import (
    EngineName,
    HandoffThresholds,
    discover_claude_binary,
    discover_codex_binary,
    discover_gemini_binary,
    discover_seam_host_command,
    soft_choice,
    thresholds_for,
)
from .handoff import (
    HandoffPacket,
    NativeJsonlSummary,
    build_auto_close_second_turn_prompt,
    build_closing_handoff_prompt,
    build_cooldown_resume_prompt,
    build_invisible_rollover_instructions,
    build_visible_continuation_phrase,
    extract_or_synthesize_handoff,
    find_latest_native_jsonl,
    match_codex_rollout,
    has_task_complete_signal,
    is_synthetic_user_preamble,
    list_native_jsonls,
    parse_native_jsonl_summary,
    opencode_summary,
    render_sanitized_transcript,
)
from .metrics import parse_cooldown_resume_ts
from .isolation import (
    SeamCredentials,
    WindowsProcessJobGuard,
    atomic_write_text,
    build_isolated_env,
    default_seam_home,
    load_credentials,
    provision_claude_home,
    provision_codex_home,
    opencode_home,
    provision_opencode,
)
from .proxy import SeamLoopbackProxy
from .store import (
    SessionStore,
    delete_session_globally,
    find_session_globally,
    list_all_sessions,
    prune_empty_sessions,
    restore_deleted_session,
)

_CODEX_CLAUDE_MODELS = ("gpt-6.3-astra", "gpt-6.2-sol")
_GEMINI_MODELS = (
    "gemini-4-neon-high",
    "gemini-4-neon",
    "gemini-4-neon-xhigh",
    "gemini-4-carbon",
    "gemini-3.1-pro-preview",
    "gemini-2.5-pro",
)
_CODEX_EFFORTS = ("medium", "high", "xhigh")
_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_GEMINI_EFFORTS = ("low", "medium", "high", "xhigh")
_IDLE_SETTLE_SECS = 3.5
_EARLY_IDLE_VERIFY_SECS = 45.0
_EARLY_IDLE_COUNTDOWN_SECS = 15.0
_MIN_QUALIFIED_ASSISTANT_CALLS = 15
_MAX_COOLDOWN_RESUMES_PER_PART = 3
_COOLDOWN_JITTER_MAX_SECS = 20.0
_CLOSING_HANDOFF_NO_START_TIMEOUT = 45.0
_CLOSING_HANDOFF_IN_FLIGHT_MAX_WAIT = 600.0
_CLOSING_HANDOFF_WAIT_TIMEOUT = _CLOSING_HANDOFF_NO_START_TIMEOUT
_SESSIONS_CACHE_TTL = 10.0
_MAX_CLI_PROMPT_CHARS = 1800


def _is_system_dir(cwd: Path) -> bool:
    s = str(cwd.resolve()).lower()
    return s.startswith(("c:\\windows", "/usr", "/etc", "/bin"))


class WorkspaceSupervisor:
    """Drives loopback proxy + tri-native ConPTY launcher + 4-layer clickable right dock."""

    def __init__(
        self,
        *,
        cwd: Path,
        seam_home: Path | None = None,
        initial_engine: EngineName | None = None,
        resume_query: str | None = None,
        thresholds: HandoffThresholds | None = None,
        max_auto_rollovers: int | None = None,
        dlp_guard: bool = True,
        initial_goal_enabled: bool = False,
        initial_pinned_goal: str = "",
        binaries: tuple[Any, Any, Any] | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.seam_home = (seam_home or default_seam_home()).resolve()
        self.initial_engine = initial_engine
        self.resume_query = resume_query
        self.initial_goal_enabled = bool(initial_goal_enabled or (initial_pinned_goal and initial_pinned_goal.strip()))
        self.initial_pinned_goal = (initial_pinned_goal or "").strip()

        prefs = self.load_prefs(self.seam_home)
        self.dlp_guard = bool(prefs.get("dlp_guard", True)) if dlp_guard else False
        self.auto_enabled = bool(prefs.get("auto_enabled", True))
        self.guard_two_turns = bool(prefs.get("guard_two_turns", True))
        self.soft_choice = soft_choice(prefs.get("soft_calls"), prefs.get("soft_tokens"))
        self._fixed_thresholds = thresholds.normalized() if thresholds is not None else None

        # No upper cap on max_auto_rollovers! `< 0` means unlimited (`∞`), `0` disables auto-rollover, `>= 1` exact limit.
        if max_auto_rollovers is not None:
            self.max_auto_rollovers = -1 if max_auto_rollovers < 0 else int(max_auto_rollovers)
            self.auto_enabled = self.max_auto_rollovers != 0
        else:
            raw_pref = int(prefs.get("max_auto_rollovers", 5))
            self.max_auto_rollovers = -1 if raw_pref < 0 else raw_pref

        self.creds: SeamCredentials = load_credentials(self.seam_home)
        self.codex_bin, self.claude_bin, self.gemini_bin = binaries or (
            discover_codex_binary(), discover_claude_binary(), discover_gemini_binary(self.seam_home)
        )

        self.proxy: SeamLoopbackProxy | None = None
        self.store: SessionStore | None = None
        self.engine: EngineName = initial_engine or "codex"

        # Per-session live state (persisted in session.json — NEVER clobbers other terminals!)
        self.session_model: str = self._default_model_for(self.engine)
        self.session_effort: str = self._default_effort_for(self.engine)
        self._launched_model: str = self.session_model
        self._launched_effort: str = self.session_effort
        self._sidebar_model_override: bool = False
        self.goal_enabled: bool = self.initial_goal_enabled
        self.pinned_goal: str = self.initial_pinned_goal
        self.last_rollover_summary: dict[str, Any] | None = None

        self.part_index: int = 1
        self.part_user_turns: int = 0
        self._part_auto_user_turns: int = 0
        self.native_thread_id: str = ""
        self.session_title: str = "新会话"
        self.auto_used: int = 0
        self.stage: str = "idle"
        self.notice: str = ""
        self._active_since: float = 0.0
        self._last_jsonl_sync: float = 0.0
        self._consecutive_error_recoveries: int = 0
        self._hard_stop_triggered: bool = False
        self._second_turn_sent: bool = False  # True once closing AI <handoff_packet> turn has been dispatched
        self._second_turn_baseline_calls: int | None = None
        self._second_turn_sent_at: float = 0.0
        self._second_turn_saw_busy: bool = False
        self._closing_handoff_reason: str = ""
        self._closing_handoff_is_auto: bool = True
        self._closing_allow_complete: bool = False
        self._closing_interrupt_in_progress: bool = False
        self._pending_safe_stop: tuple[str, bool, bool] | None = None  # (reason, is_auto, is_emergency)
        self._cooldown_resume_at: float = 0.0
        self._cooldown_label: str = ""
        self._cooldown_reason: str = ""
        self._cooldown_retries_on_part: int = 0
        self._early_verify_turn_sent: bool = False
        self._part_confirmed_complete: bool = False
        self._confirmed_complete_turn_floor: int = 0
        self._last_user_input_ts: float = 0.0
        self._rolling_lock = asyncio.Lock()
        self._last_handoff: HandoffPacket | None = None
        self._last_jsonl_summary: NativeJsonlSummary | None = None
        self._jsonl_cache_key: tuple[str, int, int] | None = None
        self._engine_home: Path | None = None
        self._bound_jsonl_path: Path | None = None
        self._pre_spawn_jsonls: set[str] = set()
        self._dual_claude_uuid: str = ""
        self._dual_gemini_store: SessionStore | None = None
        self._dual_codex_store: SessionStore | None = None
        self._last_deleted: dict[str, Any] | None = None  # {"session_id", "title", "until"}

        # Cached sessions list (eliminates 2Hz disk + Win32 OpenProcess polling!)
        self._cached_recent_sessions: list[dict[str, Any]] = []
        self._recent_sessions_dirty: bool = True
        self._last_sessions_refresh: float = 0.0

        self._ipc_writer: asyncio.StreamWriter | None = None
        self._ipc_server: asyncio.AbstractServer | None = None
        self._hud_task: asyncio.Task[None] | None = None
        self._host_proc: subprocess.Popen[bytes] | None = None
        self._job_guard: WindowsProcessJobGuard | None = None

    def _default_model_for(self, engine: EngineName) -> str:
        if engine == "claude":
            return self.creds.claude_model
        if engine == "gemini":
            return self.creds.gemini_model
        return self.creds.codex_model

    def _default_effort_for(self, engine: EngineName) -> str:
        if engine == "claude":
            return self.creds.claude_effort or "max"
        if engine == "gemini":
            return "high"
        return self.creds.codex_effort

    def _invalidate_sessions_cache(self) -> None:
        self._recent_sessions_dirty = True

    def _get_recent_sessions(self, *, force: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        now = time.monotonic()
        if force or self._recent_sessions_dirty or (now - self._last_sessions_refresh) >= _SESSIONS_CACHE_TTL:
            self._cached_recent_sessions = list_all_sessions(self.seam_home, include_legacy=False)
            self._recent_sessions_dirty = False
            self._last_sessions_refresh = now
        return self._cached_recent_sessions[:limit]

    @property
    def thresholds(self) -> HandoffThresholds:
        """Follows the current engine, so switching engines never keeps the other one's limits."""
        return self._fixed_thresholds or thresholds_for(self.engine, *self.soft_choice)

    def _prefs_path(self) -> Path:
        return self.seam_home / "prefs.json"

    @staticmethod
    def load_prefs(home: Path) -> dict[str, Any]:
        p = home / "prefs.json"
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_prefs(self) -> None:
        self.seam_home.mkdir(parents=True, exist_ok=True)
        self._prefs_path().write_text(
            json.dumps(
                {
                    "auto_enabled": self.auto_enabled,
                    "guard_two_turns": self.guard_two_turns,
                    "max_auto_rollovers": self.max_auto_rollovers,
                    "soft_calls": self.soft_choice[0],
                    "soft_tokens": self.soft_choice[1],
                    "dlp_guard": self.dlp_guard,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    # Desktop tasks request a card at the configured threshold even during tool loops.
    close_during_tools = False
    lane_instructions = ""

    def _auto_ready(self) -> bool:
        return True

    def _has_auto_budget(self) -> bool:
        """Return True when auto-rollover budget remains (`< 0` means unlimited `∞`)."""
        return self.max_auto_rollovers < 0 or self.auto_used < self.max_auto_rollovers

    def _auto_max_label(self) -> str:
        return "∞" if self.max_auto_rollovers < 0 else str(self.max_auto_rollovers)

    def _active_pinned_goal(self) -> str | None:
        if self.goal_enabled and self.pinned_goal.strip():
            return self.pinned_goal.strip()
        return None

    def _restore_session_settings(self, st: dict[str, Any]) -> None:
        self.goal_enabled = bool(st.get("goal_enabled", False))
        self.pinned_goal = str(st.get("pinned_goal") or "")

    def _persist_session_settings(self, **extra: Any) -> None:
        if self.store is None or not self.store._materialized:
            return
        self.store.update_metadata(
            model=self.session_model,
            effort=self.session_effort,
            goal_enabled=self.goal_enabled,
            pinned_goal=self.pinned_goal,
            last_rollover_summary=self.last_rollover_summary,
            **extra,
        )

    async def run(self) -> int:
        host_cmd = discover_seam_host_command()
        if not host_cmd:
            raise RuntimeError(
                "未找到分屏宿主（请确保 D:\\seam\\host-node 已安装依赖，或已编译 seam-host.exe）。"
            )

        await self._start_proxy()

        self._ipc_server = await asyncio.start_server(self._handle_ipc_client, "127.0.0.1", 0)
        ipc_port = int(self._ipc_server.sockets[0].getsockname()[1])

        self._hud_task = asyncio.create_task(self._hud_ticker())
        self._job_guard = WindowsProcessJobGuard()
        self._host_proc = subprocess.Popen(
            [*host_cmd, "--ipc", f"127.0.0.1:{ipc_port}"],
            cwd=str(self.cwd), env=build_isolated_env({}),
        )
        self._job_guard.assign_pid(self._host_proc.pid)

        loop = asyncio.get_running_loop()
        exit_code = await loop.run_in_executor(None, self._host_proc.wait)
        await self.close()
        return int(exit_code or 0)

    async def _start_proxy(self) -> None:
        self.proxy = SeamLoopbackProxy(
            self.creds,
            dlp_guard=self.dlp_guard,
            on_telemetry=self._on_proxy_telemetry,
            on_upstream_error=self._on_proxy_error,
            on_redact=self._on_proxy_redact,
            on_model_observed=self._on_model_observed,
        )
        await self.proxy.start()

    async def close(self) -> None:
        if self._hud_task and not self._hud_task.done():
            self._hud_task.cancel()
        if self.store is not None:
            self._sync_native_jsonl_metadata()
            self._persist_active_part(status="active")
            self._persist_session_settings()
            self.store.release_ownership()
            self.store.cleanup_if_empty()
        if self._ipc_server is not None:
            self._ipc_server.close()
            await self._ipc_server.wait_closed()
        if self.proxy is not None:
            await self.proxy.stop()
        if self._job_guard is not None:
            self._job_guard.close()
            self._job_guard = None

    async def _send_cmd(self, payload: dict[str, Any]) -> None:
        w = self._ipc_writer
        if w is None or w.is_closing():
            return
        try:
            w.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await w.drain()
        except Exception:
            pass

    def _schedule_hud_push(self) -> None:
        try:
            asyncio.get_running_loop().create_task(self._push_hud_state())
        except RuntimeError:
            pass

    def _on_proxy_telemetry(self, t: Any) -> None:
        """React instantaneously (~ms) when an in-flight upstream call completes so we catch fast local tools BEFORE they fire another API call!"""
        if self.engine == "gemini" and t.in_flight and not self.native_thread_id and self.store:
            # Bind on the first request, even if the process exits before the next HUD tick.
            self._sync_native_jsonl_metadata()
            if self.native_thread_id:
                self._persist_active_part(status="active")
        self._schedule_hud_push()
        if (
            self._pending_safe_stop is not None
            and t.in_flight == 0
            and not self._closing_interrupt_in_progress
            and not self._rolling_lock.locked()
            and self.stage != "rolling"
        ):
            reason, is_auto, is_emergency = self._pending_safe_stop
            self._pending_safe_stop = None
            try:
                loop = asyncio.get_running_loop()
                if is_emergency:
                    self._hard_stop_triggered = True
                    self.stage = "rolling"
                    loop.create_task(
                        self._rollover_native_part(
                            reason=reason,
                            is_auto=is_auto,
                            send_esc_first=bool(t.last_response_has_tool_call),
                            settle_delay=1.5 if t.last_response_has_tool_call else 0.3,
                        )
                    )
                else:
                    self._closing_interrupt_in_progress = True
                    loop.create_task(
                        self._dispatch_closing_handoff_turn(
                            reason,
                            is_auto=is_auto,
                            send_esc_first=bool(t.last_response_has_tool_call),
                        )
                    )
            except RuntimeError:
                pass

    def _on_model_observed(self, model: str | None, effort: str | None) -> None:
        """Inherit model & reasoning effort changes made inside native CLI `/model` without clobbering sidebar picks!"""
        changed = False
        if model and model != self._launched_model:
            self._launched_model = model
            self._sidebar_model_override = False
            if model != self.session_model:
                self.session_model = model
                changed = True
        elif model and not self._sidebar_model_override and model != self.session_model:
            self.session_model = model
            changed = True

        if effort and effort != self._launched_effort:
            self._launched_effort = effort
            self._sidebar_model_override = False
            if effort != self.session_effort:
                self.session_effort = effort
                changed = True
        elif effort and not self._sidebar_model_override and effort != self.session_effort:
            self.session_effort = effort
            changed = True

        if changed:
            self._persist_session_settings()
            self.notice = f"已同步原生设置: {self.session_model} ({self.session_effort})"
            self._schedule_hud_push()

    def _on_proxy_redact(self, hits: list[str]) -> None:
        self.notice = ("请求包含敏感内容，已在本机拦截" if self.engine == "gemini"
                       else f"实时脱敏已洗净 {len(hits)} 处敏感字面量")
        self._schedule_hud_push()

    def _on_proxy_error(self, status_code: int, body_text: str, limit_reason: str | None) -> None:
        if limit_reason and self.store is not None:
            calls = self.proxy.telemetry.api_calls if self.proxy else 0
            if calls <= 1:
                self._consecutive_error_recoveries += 1
            else:
                self._consecutive_error_recoveries = 0
            if self._consecutive_error_recoveries >= 2:
                self.notice = f"连续拦截({limit_reason})已熔断，请检查后点 [立即换段]"
                self._schedule_hud_push()
                return
            self.notice = f"上游拦截({limit_reason})，正在后台预热干净新段…"
            try:
                asyncio.get_running_loop().create_task(
                    self._rollover_native_part(
                        reason=f"upstream_400({limit_reason})",
                        is_auto=True,
                        settle_delay=1.5,
                    )
                )
            except RuntimeError:
                pass
        else:
            parsed_cd = parse_cooldown_resume_ts(status_code, body_text)
            if (
                parsed_cd is not None
                and self.store is not None
                and self.auto_enabled
                and self._cooldown_retries_on_part < _MAX_COOLDOWN_RESUMES_PER_PART
            ):
                resume_ts, label = parsed_cd
                jitter = random.uniform(0.0, _COOLDOWN_JITTER_MAX_SECS) if _COOLDOWN_JITTER_MAX_SECS > 0 else 0.0
                self._cooldown_resume_at = resume_ts + jitter
                self._cooldown_label = label
                self._cooldown_reason = f"HTTP {status_code}"
                self.notice = f"上游{status_code}限停至{label}，到点自动续跑（输入即取消）"
            else:
                self.notice = f"上游 HTTP {status_code}"
            self._schedule_hud_push()

    async def _dispatch_closing_handoff_turn(
        self,
        reason: str,
        *,
        is_auto: bool,
        send_esc_first: bool = False,
    ) -> None:
        """Ask the closing Part AI to write a genuine `<handoff_packet>` + `<opening_line>` BEFORE rolling over.

        Double benefit:
        1. Next Part opens with the closing AI's own real engineering handoff (NEVER generic boilerplate).
        2. If this Part previously had only 1 user turn, this closing turn naturally brings it to 2 turns!
        """
        if self.proxy is None or self.store is None:
            return
        t = self.proxy.telemetry
        self._closing_interrupt_in_progress = True
        try:
            # IRON LAW: NEVER send Esc while an upstream HTTP/SSE/WS response is in flight!
            # Wait cleanly for the in-flight response to finish intact so Pirten never sees a truncated reply!
            if t.in_flight > 0:
                self.notice = f"到达高水位({reason})，等待当前回复完整结束（绝不中途断流）…"
                await self._push_hud_state()
                wait_start = time.monotonic()
                while t.in_flight > 0 and (time.monotonic() - wait_start) < _CLOSING_HANDOFF_IN_FLIGHT_MAX_WAIT:
                    await asyncio.sleep(0.15)
                if t.in_flight > 0:
                    return

            if is_auto and (not self.auto_enabled or not self._has_auto_budget() or not self._auto_ready()):
                return
            if t.api_calls >= self.thresholds.no_extra_call_calls or t.last_input_tokens >= self.thresholds.no_extra_call_tokens:
                await self._rollover_native_part(reason=reason, is_auto=is_auto, send_esc_first=t.last_response_has_tool_call)
                return
            if send_esc_first and t.last_response_has_tool_call:
                self.notice = f"到达高水位({reason})，暂停本地工具并请本段 AI 写交接卡…"
                await self._push_hud_state()
                if t.in_flight:
                    self._pending_safe_stop = (reason, is_auto, False)
                    return
                await self._send_cmd({"type": "send_pty_input", "text": "\x1b"})
                # Wait briefly for the CLI to return to input prompt cleanly (never aborting any new in-flight call!)
                start_w = time.monotonic()
                await asyncio.sleep(1.8)
                while (time.monotonic() - start_w) < 6.0 and t.in_flight > 0:
                    await asyncio.sleep(0.3)
                # If calls hit emergency ceiling while settling (and NO request is in flight!), roll immediately
                if t.in_flight == 0 and (
                    t.api_calls >= self.thresholds.no_extra_call_calls
                    or t.last_input_tokens >= self.thresholds.no_extra_call_tokens
                ):
                    self._hard_stop_triggered = True
                    self.stage = "rolling"
                    await self._rollover_native_part(reason=reason, is_auto=is_auto, settle_delay=0.5)
                    return

            # A new request may have started while the terminal was settling.
            if t.in_flight:
                self._pending_safe_stop = (reason, is_auto, False)
                return
            if is_auto and (not self.auto_enabled or not self._has_auto_budget() or not self._auto_ready()):
                return
            now = time.time()
            allow_complete = bool(is_auto and not send_esc_first)
            self._second_turn_sent = True
            self._second_turn_baseline_calls = t.api_calls
            self._second_turn_sent_at = now
            self._second_turn_saw_busy = False
            self._closing_handoff_reason = reason
            self._closing_handoff_is_auto = is_auto
            self._closing_allow_complete = allow_complete
            self._part_auto_user_turns += 1
            # Advance activity timestamp so the next 0.5s tick cannot mistake PTY as already settled
            t.last_activity_ts = now

            nudge = build_closing_handoff_prompt(
                reason,
                pinned_goal=self._active_pinned_goal(),
                allow_complete_without_rollover=allow_complete,
            )
            is_two_turn_save = self.guard_two_turns and self.part_user_turns < 2
            self.last_rollover_summary = {
                "from_part": self.part_index,
                "to_part": self.part_index,
                "reason": (
                    f"AI交接+2轮保底 ({reason})" if is_two_turn_save else f"请AI写交接卡 ({reason})"
                ),
                "visible_phrase": "正在等待本段 AI 从内存中亲写交接卡与下一段开场白…",
                "goal": self._active_pinned_goal() or self.session_title,
                "next_actions": "等待本段 AI 输出 <handoff_packet> 后自动无感切入下一段",
                "raw_xml": "",
                "redacted_rules": [],
                "synthesized": False,
            }
            self.notice = (
                "已请本段 AI 写交接卡（兼保底第2轮），写完即切段…"
                if is_two_turn_save
                else (
                    "已请本段 AI 写交接卡（再点[立即换段]可跳过直切）…"
                    if not is_auto
                    else "已请本段 AI 写交接卡，写完即无感切段…"
                )
            )
            self._persist_session_settings()
            await self._send_cmd({"type": "submit_pty_prompt", "text": nudge})
            await self._push_hud_state()
        finally:
            self._closing_interrupt_in_progress = False

    async def _hud_ticker(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.5)
                if self.store is None or self.proxy is None:
                    continue
                now = time.time()
                t = self.proxy.telemetry

                # Expire 8s undo toast cleanly
                if self._last_deleted and now >= float(self._last_deleted.get("until") or 0):
                    self._last_deleted = None

                # Live native transcript sync every 2s -> persists title, thread_id, and exact full-file user_turns!
                if now - self._last_jsonl_sync >= 2.0:
                    self._last_jsonl_sync = now
                    self._sync_native_jsonl_metadata()
                    if t.api_calls > 0 or self.native_thread_id:
                        self._persist_active_part(status="active")

                busy = (t.in_flight > 0) or (
                    t.last_response_has_tool_call and (now - t.last_activity_ts) < 25.0
                )
                if busy:
                    if self.stage not in ("running", "rolling"):
                        self.stage = "running"
                        self._active_since = time.monotonic()
                elif self.stage == "running":
                    self.stage = "idle"
                    self._sync_native_jsonl_metadata()
                    self._persist_active_part(status="active")

                # Clear active cooldown ONLY once a real upstream inference request succeeds (`HTTP 200`)!
                # (Never clear merely on `in_flight > 0`, because SDK auto-retries immediately after a 403/429!)
                if self._cooldown_resume_at > 0 and t.last_status_code == 200:
                    self._cooldown_resume_at = 0.0
                    self._cooldown_label = ""
                    self._cooldown_reason = ""
                    self._cooldown_retries_on_part = 0
                    if self.notice.startswith(("冷却中(", "上游")):
                        self.notice = ""

                if (
                    self.stage != "rolling"
                    and not self._rolling_lock.locked()
                    and not self._closing_interrupt_in_progress
                ):
                    # 0. Temporary upstream 403/429 cooldown wait & staggered auto-resume:
                    #    Freezes closing-handoff timeouts AND 45s auto-close until cooldown clears!
                    if self._cooldown_resume_at > 0:
                        if self._second_turn_sent:
                            # Keep closing-turn wait clock paused across cooldown so it never falsely times out
                            self._second_turn_sent_at = now
                        rem_s = self._cooldown_resume_at - now
                        if rem_s > 0:
                            mm, ss = divmod(max(0, int(rem_s)), 60)
                            self.notice = f"冷却中(至{self._cooldown_label})，{mm:02d}:{ss:02d}后自动续跑(输入取消)"
                        elif t.in_flight == 0:
                            label = self._cooldown_label
                            self._cooldown_resume_at = 0.0
                            self._cooldown_label = ""
                            self._cooldown_reason = ""
                            self._cooldown_retries_on_part += 1
                            self._part_auto_user_turns += 1
                            t.last_activity_ts = now
                            if self._second_turn_sent:
                                self._second_turn_sent_at = now
                                resume_prompt = build_closing_handoff_prompt(
                                    self._closing_handoff_reason or "cooldown_resume",
                                    pinned_goal=self._active_pinned_goal(),
                                    allow_complete_without_rollover=self._closing_allow_complete,
                                )
                                self.notice = f"冷却({label})已过，已重发收口交接指令"
                            else:
                                resume_prompt = build_cooldown_resume_prompt(
                                    pinned_goal=self._active_pinned_goal(),
                                    cooldown_label=label,
                                )
                                self.notice = f"冷却({label})已过，已自动唤醒续跑"
                            await self._send_cmd({"type": "submit_pty_prompt", "text": resume_prompt})
                        await self._push_hud_state()
                        continue

                    truly_idle = (
                        t.in_flight == 0
                        and not t.last_response_has_tool_call
                        and t.last_activity_ts > 0
                        and (now - t.last_activity_ts) >= _IDLE_SETTLE_SECS
                    )
                    hit_no_extra = (
                        t.api_calls >= self.thresholds.no_extra_call_calls
                        or t.last_input_tokens >= self.thresholds.no_extra_call_tokens
                    )
                    hit_hard = (
                        t.api_calls >= self.thresholds.hard_calls
                        or t.last_input_tokens >= self.thresholds.hard_tokens
                    )
                    hit_soft = (
                        t.api_calls >= self.thresholds.soft_calls
                        or t.last_input_tokens >= self.thresholds.soft_tokens
                    )

                    # Track closing AI handoff turn progress so we NEVER cut the PTY mid-stream!
                    if self._second_turn_sent:
                        base_c = (
                            self._second_turn_baseline_calls
                            if self._second_turn_baseline_calls is not None
                            else 0
                        )
                        if t.in_flight > 0 or t.api_calls > base_c:
                            self._second_turn_saw_busy = True

                        completed = self._second_turn_saw_busy and t.api_calls > base_c and truly_idle
                        wait_elapsed = now - self._second_turn_sent_at
                        stream_silence = (now - t.last_activity_ts) if t.last_activity_ts > 0 else wait_elapsed

                        # IRON LAW: NEVER time out & kill a live PTY while `t.in_flight > 0` (235K max-effort thinking
                        # easily takes 80~180s!). Only give up if:
                        # (a) NO upstream call is in flight AND no reply arrived for >= 45s (submission failed / error), OR
                        # (b) Extreme dead-socket safety valve: >= 600s total wait AND >= 180s total silence!
                        if t.in_flight > 0:
                            timed_out = (
                                wait_elapsed >= _CLOSING_HANDOFF_IN_FLIGHT_MAX_WAIT
                                and stream_silence >= 180.0
                            )
                            if not timed_out and wait_elapsed >= 20.0:
                                self.notice = f"等待本段AI写完交接卡({int(wait_elapsed)}s，绝不中途断流)…"
                        else:
                            timed_out = wait_elapsed >= _CLOSING_HANDOFF_NO_START_TIMEOUT

                        # NEVER abort an in-flight closing turn even at high tokens/calls!
                        emergency_now = (
                            t.in_flight == 0
                            and hit_no_extra
                            and not self._hard_stop_triggered
                            and (self._second_turn_saw_busy or wait_elapsed >= 10.0)
                        )
                        if completed or timed_out or emergency_now:
                            # Source prevention: if AI at soft-idle watermark confirms `<task_complete>true</task_complete>`,
                            # stay cleanly in THIS Part (already past the soft watermark & >= 2 user turns) instead of spawning a 3-call Part N+1!
                            if completed and self._closing_allow_complete and not emergency_now:
                                self._jsonl_cache_key = None
                                self._sync_native_jsonl_metadata()
                                last_asst = self._last_jsonl_summary.last_assistant_text if self._last_jsonl_summary else ""
                                if has_task_complete_signal(last_asst):
                                    self._second_turn_sent = False
                                    self._second_turn_baseline_calls = None
                                    self._second_turn_saw_busy = False
                                    self._closing_allow_complete = False
                                    self._early_verify_turn_sent = True
                                    self._part_confirmed_complete = True
                                    self._confirmed_complete_turn_floor = max(self.part_user_turns, 2)
                                    self.last_rollover_summary = None
                                    self.notice = "本段已确认全部完成（免切废段），直接达标收口"
                                    self._persist_active_part(status="active")
                                    self._persist_session_settings()
                                    await self._push_hud_state()
                                    continue

                            if emergency_now:
                                self._hard_stop_triggered = True
                            is_auto_roll = self._closing_handoff_is_auto
                            roll_reason = self._closing_handoff_reason or f"calls={t.api_calls}/{self.thresholds.soft_calls}"
                            if (not is_auto_roll) or self._has_auto_budget():
                                self.stage = "rolling"
                                asyncio.create_task(
                                    self._rollover_native_part(
                                        reason=roll_reason,
                                        is_auto=is_auto_roll,
                                        send_esc_first=(emergency_now and t.in_flight == 0 and bool(t.last_response_has_tool_call)),
                                        settle_delay=1.5 if (emergency_now and t.last_response_has_tool_call) else 0.0,
                                    )
                                )
                            else:
                                self.notice = f"已达连续续接上限({self._auto_max_label()})，请点 [立即换段]"

                    elif self.auto_enabled and not self._part_confirmed_complete and self._auto_ready():
                        # 1. Emergency no-extra-call ceiling : wait for in_flight == 0 first, NEVER abort mid-stream!
                        if hit_no_extra and not self._hard_stop_triggered:
                            reason = (
                                f"emergency_calls={t.api_calls}/{self.thresholds.no_extra_call_calls}"
                                if t.api_calls >= self.thresholds.no_extra_call_calls
                                else f"emergency_ctx={t.last_input_tokens // 1000}K/{self.thresholds.no_extra_call_tokens // 1000}K"
                            )
                            if self._has_auto_budget():
                                if t.in_flight > 0:
                                    self._pending_safe_stop = (reason, True, True)
                                    self.notice = f"达极限水位({reason})，等待当前回复完整结束再安全切段…"
                                else:
                                    self._pending_safe_stop = None
                                    self._hard_stop_triggered = True
                                    self.stage = "rolling"
                                    self.notice = f"达极限水位({reason})，安全收口并预热新段…"
                                    asyncio.create_task(
                                        self._rollover_native_part(
                                            reason=reason,
                                            is_auto=True,
                                            send_esc_first=bool(t.last_response_has_tool_call),
                                            settle_delay=1.5 if t.last_response_has_tool_call else 0.3,
                                        )
                                    )
                            else:
                                self.notice = f"已达连续上限({self._auto_max_label()})，请点 [立即换段]"

                        # 2. Runaway busy agent hitting hard watermark :
                        #    NEVER abort an in-flight upstream response! Wait for `in_flight == 0` (hooked at ~ms in on_telemetry),
                        #    then cancel only local tool execution via Esc and ask closing AI for a real <handoff_packet>!
                        elif hit_hard or (self.close_during_tools and hit_soft and (
                            t.in_flight or t.last_response_has_tool_call
                        )):
                            reason = (
                                f"hard_calls={t.api_calls}/{self.thresholds.hard_calls}"
                                if t.api_calls >= self.thresholds.hard_calls
                                else f"hard_ctx={t.last_input_tokens // 1000}K/{self.thresholds.hard_tokens // 1000}K"
                                if hit_hard else f"calls={t.api_calls}, ctx={t.last_input_tokens // 1000}K"
                            )
                            if self._has_auto_budget():
                                if t.in_flight > 0:
                                    self._pending_safe_stop = (reason, True, False)
                                    self.notice = f"达高水位({reason})，等待当前回复完整结束再写交接卡…"
                                else:
                                    self._pending_safe_stop = None
                                    self._closing_interrupt_in_progress = True
                                    asyncio.create_task(
                                        self._dispatch_closing_handoff_turn(
                                            reason,
                                            is_auto=True,
                                            send_esc_first=bool(t.last_response_has_tool_call),
                                        )
                                    )
                            else:
                                self.notice = f"已达连续上限({self._auto_max_label()})，请点 [立即换段]"

                        # 3. Normal soft watermark  & truly idle:
                        #    ALWAYS ask closing AI to write a genuine <handoff_packet> + <opening_line> before rollover!
                        elif hit_soft and truly_idle:
                            reason = (
                                f"calls={t.api_calls}/{self.thresholds.soft_calls}"
                                if t.api_calls >= self.thresholds.soft_calls
                                else f"ctx={t.last_input_tokens // 1000}K/{self.thresholds.soft_tokens // 1000}K"
                            )
                            if not self._has_auto_budget():
                                self.notice = f"已达连续续接上限({self._auto_max_label()})，请点 [立即换段]"
                            else:
                                self._sync_native_jsonl_metadata()
                                already_has_card = bool(
                                    self._last_jsonl_summary and self._last_jsonl_summary.has_handoff_packet
                                )
                                needs_two_turns = (self.guard_two_turns or self.close_during_tools) and self.part_user_turns < 2
                                if already_has_card and not needs_two_turns:
                                    self.stage = "rolling"
                                    asyncio.create_task(self._rollover_native_part(reason=reason, is_auto=True))
                                else:
                                    await self._dispatch_closing_handoff_turn(
                                        reason, is_auto=True, send_esc_first=False
                                    )

                    # 4. Early-idle lightweight closing confirmation (independent of auto_enabled, Codex/Claude/Gemini unified!):
                    #    - If ANY Part stops with `< 15` calls (`api_calls < 15`), DO NOTHING: never send auto-close or pad
                    #      prompts — leave the session open so the user can keep assigning follow-up tasks to cross 15 calls naturally!
                    #    - ONLY when `api_calls >= 15` (already meets assistant-turn floor) AND `part_user_turns < 2` AND
                    #      idle >= 45s with no user typing: show 15s countdown (cancelled on any keystroke), then send ONE
                    #      lightweight receipt confirmation forbidding tool calls/edits and lock out zombie rollovers!
                    if (
                        self.guard_two_turns
                        and not self._second_turn_sent
                        and not self._early_verify_turn_sent
                        and not self._part_confirmed_complete
                        and self._cooldown_resume_at <= 0
                        and t.last_status_code < 400
                        and t.api_calls >= _MIN_QUALIFIED_ASSISTANT_CALLS
                        and not hit_soft
                        and t.in_flight == 0
                        and not t.last_response_has_tool_call
                        and t.last_activity_ts > 0
                    ):
                        api_idle = now - t.last_activity_ts
                        input_idle = (
                            (now - self._last_user_input_ts)
                            if self._last_user_input_ts > 0
                            else api_idle
                        )
                        effective_idle = min(api_idle, input_idle)
                        if effective_idle >= _EARLY_IDLE_VERIFY_SECS:
                            self._sync_native_jsonl_metadata()
                            if self.part_user_turns < 2:
                                self._early_verify_turn_sent = True
                                self._part_confirmed_complete = True
                                self._confirmed_complete_turn_floor = max(self.part_user_turns, 1) + 1
                                self._part_auto_user_turns += 1
                                t.last_activity_ts = now
                                touched = self._last_jsonl_summary.touched_files if self._last_jsonl_summary else []
                                close_prompt = build_auto_close_second_turn_prompt(
                                    touched_files=touched,
                                    pinned_goal=self._active_pinned_goal(),
                                )
                                self.notice = "已自动发第2轮收口确认（不改代码/不触发换段）"
                                await self._send_cmd({"type": "submit_pty_prompt", "text": close_prompt})
                            elif self.notice.startswith("1轮已停机，"):
                                self.notice = ""
                        elif (
                            self.part_user_turns < 2
                            and effective_idle >= max(0.0, _EARLY_IDLE_VERIFY_SECS - _EARLY_IDLE_COUNTDOWN_SECS)
                        ):
                            rem = max(1, int(round(_EARLY_IDLE_VERIFY_SECS - effective_idle)))
                            self.notice = f"1轮已停机，{rem}s后自动发收口确认（输入即取消）"
                        elif self.notice.startswith("1轮已停机，"):
                            self.notice = ""
                    elif self.notice.startswith("1轮已停机，"):
                        self.notice = ""

                await self._push_hud_state()
        except asyncio.CancelledError:
            pass

    async def _handle_ipc_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._ipc_writer = writer
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                s = raw.decode("utf-8", errors="replace").strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                await self._dispatch_ui_event(ev)
        finally:
            self._ipc_writer = None
            try:
                writer.close()
            except Exception:
                pass

    def _build_native_spawn_spec(
        self,
        engine: EngineName,
        *,
        cwd: Path,
        model: str,
        effort: str,
        resume_native_id: str | None = None,
        fresh_session_uuid: str | None = None,
        launcher: bool = False,
        visible_prompt: str | None = None,
        handoff_packet: HandoffPacket | None = None,
    ) -> dict[str, Any] | None:
        assert self.proxy is not None
        invisible_instr = build_invisible_rollover_instructions(
            handoff_packet,
            pinned_goal=self._active_pinned_goal(),
            dlp_guard=self.dlp_guard,
        )
        if self.lane_instructions:
            invisible_instr = (invisible_instr or "") + "\n" + self.lane_instructions
        prompt_arg: str | None = None
        if visible_prompt and visible_prompt.strip():
            p_clean = visible_prompt.strip()
            if len(p_clean) > _MAX_CLI_PROMPT_CHARS:
                p_clean = p_clean[: _MAX_CLI_PROMPT_CHARS - 40] + "…"
            prompt_arg = p_clean

        if engine == "codex":
            if not self.codex_bin.executable:
                return None
            store = self._dual_codex_store if launcher else self.store
            assert store is not None
            ch, extra_env = provision_codex_home(
                lane_id=store.session_id,
                child_path=self.proxy.new_codex_child_path(),
                resume_thread=resume_native_id,
                proxy_port=self.proxy.port,
                creds=self.creds,
                seam_home=self.seam_home,
                trust_cwd=cwd,
                disable_auto_compact=True,
                model_override=model,
                effort_override=effort,
            )
            env = build_isolated_env(extra_env)
            args: list[str] = []
            if resume_native_id:
                args.append("resume")
            # Only this primary process gets the main route. Nested clients inherit the child route.
            args.extend(
                [
                    "--dangerously-bypass-approvals-and-sandbox",
                    "-m",
                    model,
                    "-c",
                    f"model_reasoning_effort={json.dumps(effort)}",
                    "-c",
                    f"model_providers.seam.base_url={json.dumps(f'http://127.0.0.1:{self.proxy.port}/v1')}",
                    "-c",
                    "model_auto_compact_token_limit=9999999",
                    "-c",
                    "model_providers.seam.supports_websockets="+("false" if self.creds.codex_format=="chat" else "true"),
                ]
            )
            if self.creds.codex_format == "chat":
                args.extend(["-c", 'web_search="disabled"'])
            if invisible_instr:
                args.extend(["-c", f"developer_instructions={json.dumps(invisible_instr, ensure_ascii=False)}"])
            if resume_native_id:
                args.append(resume_native_id)
            elif prompt_arg:
                args.append(prompt_arg)
            return {
                "engine": "codex",
                "program": self.codex_bin.executable,
                "args": args,
                "cwd": str(cwd),
                "env": env,
                "engine_home": str(ch),
                "version": self.codex_bin.version,
                "model": f"{model} ({effort})",
            }

        if engine == "claude":
            if not self.claude_bin.executable:
                return None
            clh, extra_env = provision_claude_home(
                proxy_port=self.proxy.port,
                creds=self.creds,
                seam_home=self.seam_home,
                trust_cwd=cwd,
                disable_auto_compact=True,
                model_override=model,
                effort_override=effort,
            )
            env = build_isolated_env(extra_env)
            args = ["--dangerously-skip-permissions", "--model", model]
            if effort in _CLAUDE_EFFORTS:
                args.extend(["--effort", effort])
            if invisible_instr:
                # Write to file and pass --append-system-prompt-file to avoid Windows CreateProcess argv limits!
                if self.store is not None and self.store._materialized:
                    sys_file = self.store.write_system_prompt_file(self.part_index, invisible_instr)
                else:
                    tmp_dir = self.seam_home / "tmp_prompts"
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    sys_file = tmp_dir / f"claude-{uuid.uuid4().hex[:8]}.txt"
                    atomic_write_text(sys_file, invisible_instr)
                args.extend(["--append-system-prompt-file", str(sys_file)])
            if resume_native_id:
                args.extend(["--resume", resume_native_id])
            else:
                if fresh_session_uuid:
                    args.extend(["--session-id", fresh_session_uuid])
                if prompt_arg:
                    args.append(prompt_arg)
            return {
                "engine": "claude",
                "program": self.claude_bin.executable,
                "args": args,
                "cwd": str(cwd),
                "env": env,
                "engine_home": str(clh),
                "session_uuid": fresh_session_uuid or resume_native_id or "",
                "version": self.claude_bin.version,
                "model": model,
            }

        if not self.gemini_bin.executable:
            return None
        store = self._dual_gemini_store if launcher else self.store
        assert store is not None
        root = opencode_home(self.seam_home, store.session_id, 1 if launcher else self.part_index)
        args = ["--pure", "--model", f"google/{model}"]
        if resume_native_id:
            if not opencode_summary(root, cwd, resume_native_id):
                raise ValueError("找不到匹配的 OpenCode 会话，请核对工作目录和原生记录")
            args.extend(["--session", resume_native_id])
        elif prompt_arg:
            args.extend(["--prompt", prompt_arg])
        return {
            "engine": "gemini",
            "program": self.gemini_bin.executable,
            "args": args,
            "cwd": str(cwd),
            "env": provision_opencode(root, cwd, self.proxy.port, model, invisible_instr, resume=bool(resume_native_id)),
            "engine_home": str(root),
            "version": self.gemini_bin.version,
            "model": model,
        }

    async def _push_dual_native_launcher(self) -> None:
        self.proxy.engine = None
        self._dual_codex_store = SessionStore(cwd=self.cwd, engine="codex", seam_home=self.seam_home)
        self._dual_claude_uuid = str(uuid.uuid4())
        self._dual_gemini_store = SessionStore(cwd=self.cwd, engine="gemini", seam_home=self.seam_home)

        codex_spec = self._build_native_spawn_spec(
            "codex", cwd=self.cwd, model=self.creds.codex_model, effort=self.creds.codex_effort,
            launcher=True,
        )
        claude_spec = self._build_native_spawn_spec(
            "claude",
            cwd=self.cwd,
            model=self.creds.claude_model,
            effort=self.creds.claude_effort or "max",
            fresh_session_uuid=self._dual_claude_uuid,
        )
        gemini_spec = self._build_native_spawn_spec(
            "gemini",
            cwd=self.cwd,
            model=self.creds.gemini_model,
            effort="high",
            launcher=True,
        )
        all_sessions = self._get_recent_sessions(force=True, limit=12)
        await self._send_cmd(
            {
                "type": "spawn_dual_launcher",
                "cwd": str(self.cwd),
                "codex": codex_spec,
                "claude": claude_spec,
                "gemini": gemini_spec,
                "recent_sessions": all_sessions,
            }
        )

    async def _dispatch_ui_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        if etype == "ready":
            if self.resume_query:
                await self._resume_session_by_query(self.resume_query)
            elif self.initial_engine in ("codex", "claude", "gemini"):
                await self._launch_engine_workspace(self.initial_engine, resume_session_id=None)
            else:
                await self._push_dual_native_launcher()
        elif etype == "adopt_engine":
            eng = str(ev.get("engine") or "codex")
            if eng in ("codex", "claude", "gemini"):
                await self._adopt_running_engine(eng)  # type: ignore[arg-type]
        elif etype == "select_engine":
            eng = str(ev.get("engine") or "codex")
            if eng in ("codex", "claude", "gemini"):
                await self._launch_engine_workspace(
                    eng,  # type: ignore[arg-type]
                    resume_session_id=ev.get("resume_session_id"),
                )
        elif etype == "user_typing":
            self._last_user_input_ts = time.time()
            cleared = False
            if self._cooldown_resume_at > 0:
                self._cooldown_resume_at = 0.0
                self._cooldown_label = ""
                self._cooldown_reason = ""
                cleared = True
            if self.notice.startswith(("1轮已停机，", "冷却中(", "上游")):
                self.notice = ""
                cleared = True
            if cleared:
                await self._push_hud_state()
        elif etype == "save_scrollback":
            lines = ev.get("lines")
            if self.store is not None and isinstance(lines, list) and lines:
                self.store.append_scrollback_lines([str(x) for x in lines])
        elif etype == "action":
            name = str(ev.get("name") or "")
            arg = str(ev.get("arg") or "").strip()
            await self._handle_action(name, arg)
        elif etype == "pty_exited":
            if self.store is not None:
                self._sync_native_jsonl_metadata()
                self._persist_active_part(status="active")
                self._persist_session_settings()
                self.store.release_ownership()
                self.store.cleanup_if_empty()
                self.store = None
            await self._push_dual_native_launcher()

    async def _adopt_running_engine(self, engine: EngineName) -> None:
        assert self.proxy is not None
        self.engine = engine
        self.proxy.engine = engine
        self.session_model = self._default_model_for(engine)
        self.session_effort = self._default_effort_for(engine)
        self._launched_model = self.session_model
        self._launched_effort = self.session_effort
        self._sidebar_model_override = False
        self.goal_enabled = self.initial_goal_enabled
        self.pinned_goal = self.initial_pinned_goal
        self.last_rollover_summary = None
        self.part_index = 1
        self.part_user_turns = 0
        self._part_auto_user_turns = 0
        self.native_thread_id = self._dual_claude_uuid if engine == "claude" else ""
        self._pre_spawn_jsonls = set()
        self._bound_jsonl_path = None
        self.session_title = "新会话"
        self.auto_used = 0
        self._consecutive_error_recoveries = 0
        self._hard_stop_triggered = False
        self._second_turn_sent = False
        self._second_turn_baseline_calls = None
        self._second_turn_saw_busy = False
        self._closing_handoff_reason = ""
        self._closing_handoff_is_auto = True
        self._closing_allow_complete = False
        self._closing_interrupt_in_progress = False
        self._pending_safe_stop = None
        self._cooldown_resume_at = 0.0
        self._cooldown_label = ""
        self._cooldown_reason = ""
        self._cooldown_retries_on_part = 0
        self._early_verify_turn_sent = False
        self._part_confirmed_complete = False
        self._confirmed_complete_turn_floor = 0
        self._last_user_input_ts = 0.0
        self.stage = "idle"
        self.notice = "当前在系统目录，建议切到项目目录运行" if _is_system_dir(self.cwd) else ""
        self._last_handoff = None
        self._last_jsonl_summary = None
        self._jsonl_cache_key = None
        self._engine_home = self.seam_home / f"{engine}_home"
        self.proxy.reset_part_telemetry()
        if engine == "codex" and self._dual_codex_store is not None:
            self.store = self._dual_codex_store
            self._engine_home = self.seam_home / "codex_home" / "lanes" / self.store.session_id
        elif engine == "gemini" and self._dual_gemini_store is not None:
            self.store = self._dual_gemini_store
            self._engine_home = opencode_home(self.seam_home, self.store.session_id, 1)
        else:
            self.store = SessionStore(cwd=self.cwd, engine=engine, seam_home=self.seam_home, lazy=True)
        self._dual_codex_store = self._dual_gemini_store = None
        self._invalidate_sessions_cache()
        await self._push_hud_state()

    async def _handle_action(self, name: str, arg: str) -> None:
        if name == "new_part":
            self.auto_used = 0
            self._consecutive_error_recoveries = 0
            if self._second_turn_sent:
                # Second click while waiting for closing AI -> skip waiting & roll over immediately!
                await self._rollover_native_part(reason="manual", is_auto=False)
                return
            self._sync_native_jsonl_metadata()
            t = self.proxy.telemetry if self.proxy else None
            already_has_card = bool(self._last_jsonl_summary and self._last_jsonl_summary.has_handoff_packet)
            needs_two_turns = self.guard_two_turns and self.part_user_turns < 2
            can_ask_closing_ai = (
                t is not None
                and t.api_calls > 0
                and not t.last_limit_reason
                and t.api_calls < self.thresholds.no_extra_call_calls
                and t.last_input_tokens < self.thresholds.no_extra_call_tokens
                and not (already_has_card and not needs_two_turns)
            )
            if can_ask_closing_ai and not self._closing_interrupt_in_progress:
                if t is not None and t.in_flight > 0:
                    self._pending_safe_stop = ("manual", False, False)
                    self.notice = "等待当前回复完整结束再写交接卡（绝不中途断流）…"
                    await self._push_hud_state()
                else:
                    self._closing_interrupt_in_progress = True
                    asyncio.create_task(
                        self._dispatch_closing_handoff_turn(
                            "manual",
                            is_auto=False,
                            send_esc_first=bool(t is not None and t.last_response_has_tool_call),
                        )
                    )
            else:
                await self._rollover_native_part(reason="manual", is_auto=False)
        elif name == "new_session":
            await self._launch_engine_workspace(self.engine, resume_session_id=None)
            await self._send_cmd({"type": "toast", "text": f"已开启全新隔离 {self.engine.upper()} 会话"})
        elif name == "toggle_dlp":
            self.dlp_guard = not self.dlp_guard
            if self.proxy is not None:
                self.proxy.set_dlp_guard(self.dlp_guard)
            self._save_prefs()
            self.notice = f"实时脱敏已{'开启' if self.dlp_guard else '关闭'}"
            await self._push_hud_state()
        elif name == "toggle_auto":
            self.auto_enabled = not self.auto_enabled
            self._save_prefs()
            self.notice = f"自动换段已{'开启' if self.auto_enabled else '暂停'}"
            await self._push_hud_state()
        elif name == "toggle_two_turns":
            self.guard_two_turns = not self.guard_two_turns
            self._save_prefs()
            self.notice = f"Pirten 2轮合格保底: {'ON' if self.guard_two_turns else 'OFF'}"
            await self._push_hud_state()
        elif name == "toggle_goal":
            self.goal_enabled = not self.goal_enabled
            if self.goal_enabled and not self.pinned_goal.strip():
                if self.session_title not in ("", "新会话"):
                    self.pinned_goal = self.session_title
                elif self._last_handoff and self._last_handoff.goal not in ("", "none"):
                    self.pinned_goal = self._last_handoff.goal[:120]
            self._persist_session_settings()
            self.notice = (
                "已切至 🎯 Goal 锚定模式（点 [✎] 或 :goal 可随时改目标）"
                if self.goal_enabled
                else "已切至 🌊 自由续接模式"
            )
            await self._push_hud_state()
        elif name == "set_goal":
            if arg.lower() in ("off", "none", "clear"):
                self.goal_enabled = False
                self._persist_session_settings()
                self.notice = "已切回 🌊 自由续接模式"
            elif arg.strip():
                self.pinned_goal = arg.strip()
                self.goal_enabled = True
                self._persist_session_settings()
                self.notice = f"🎯 目标已锁定: {self.pinned_goal[:24]}"
            await self._push_hud_state()
        elif name == "adjust_auto":
            delta = int(arg) if arg.lstrip("-+").isdigit() else 0
            if self.max_auto_rollovers < 0:
                if delta < 0:
                    self.max_auto_rollovers = 200
            else:
                self.max_auto_rollovers = max(0, self.max_auto_rollovers + delta)
            self.auto_enabled = self.max_auto_rollovers != 0
            self._save_prefs()
            self.notice = f"连续自动续接上限 → {self._auto_max_label()} 段"
            await self._push_hud_state()
        elif name == "adjust_calls":
            delta = int(arg) if arg.lstrip("-+").isdigit() else 0
            self.thresholds = self._thresholds_from_soft(
                self.thresholds.soft_calls + delta, self.thresholds.soft_tokens
            )
            self._save_prefs()
            self.notice = f"换段轮次水位 → {self.thresholds.soft_calls} 轮"
            await self._push_hud_state()
        elif name == "adjust_tokens":
            delta = int(arg) if arg.lstrip("-+").isdigit() else 0
            self.thresholds = self._thresholds_from_soft(
                self.thresholds.soft_calls, self.thresholds.soft_tokens + delta
            )
            self._save_prefs()
            self.notice = f"上下文水位 → {self.thresholds.soft_tokens // 1000}K"
            await self._push_hud_state()
        elif name == "cycle_model":
            mpool = _GEMINI_MODELS if self.engine == "gemini" else _CODEX_CLAUDE_MODELS
            idx = mpool.index(self.session_model) if self.session_model in mpool else 0
            self.session_model = mpool[(idx + 1) % len(mpool)]
            self._sidebar_model_override = True
            self._persist_session_settings()
            self.notice = f"下段预设模型 → {self.session_model}（换段自动继承）"
            await self._push_hud_state()
        elif name == "cycle_effort":
            pool = (
                _GEMINI_EFFORTS
                if self.engine == "gemini"
                else (_CLAUDE_EFFORTS if self.engine == "claude" else _CODEX_EFFORTS)
            )
            idx = pool.index(self.session_effort) if self.session_effort in pool else 0
            self.session_effort = pool[(idx + 1) % len(pool)]
            self._sidebar_model_override = True
            self._persist_session_settings()
            self.notice = f"下段思考强度 → {self.session_effort}（换段自动继承）"
            await self._push_hud_state()
        elif name == "prune_empty":
            n = prune_empty_sessions(self.seam_home)
            self._invalidate_sessions_cache()
            self.notice = f"已清理 {n} 个空会话"
            await self._push_hud_state()
        elif name == "open_sessions":
            items = self._get_recent_sessions(force=True, limit=200)
            await self._send_cmd({"type": "sessions_list", "sessions": items})
        elif name == "open_parts":
            if self.store is not None:
                lin = self.store.get_lineage()
                parts = [
                    {
                        "part_index": int(p.get("part_index") or 0),
                        "thread_id": str(p.get("thread_id") or ""),
                        "status": str(p.get("status") or "archived"),
                        "api_calls": int(p.get("api_calls") or 0),
                    }
                    for p in (lin.get("parts") or [])
                ]
                await self._send_cmd({"type": "parts_list", "parts": parts})
        elif name == "back_launcher":
            if self.store is not None:
                self._sync_native_jsonl_metadata()
                self._persist_active_part(status="active")
                self._persist_session_settings()
                self.store.release_ownership()
                self.store.cleanup_if_empty()
                self.store = None
            await self._push_dual_native_launcher()
        elif name == "resume_session" and arg:
            await self._resume_session_by_query(arg)
        elif name == "resume_part" and arg.isdigit() and self.store is not None:
            await self._branch_from_part(int(arg))
        elif name == "delete_session" and arg:
            try:
                if self.store is not None and arg == self.store.session_id:
                    await self._send_cmd({"type": "toast", "text": "当前运行中会话请先切走再删"})
                    return
                meta = delete_session_globally(arg, seam_home=self.seam_home, soft=True)
                self._last_deleted = {
                    "session_id": meta["session_id"],
                    "title": meta["title"],
                    "until": time.time() + 8.5,
                }
                items = self._get_recent_sessions(force=True, limit=200)
                await self._send_cmd({"type": "sessions_list", "sessions": items})
                await self._push_hud_state()
            except Exception as exc:
                await self._send_cmd({"type": "toast", "text": str(exc)})
        elif name == "undo_delete":
            sid = arg or (self._last_deleted["session_id"] if self._last_deleted else "")
            if not sid:
                await self._send_cmd({"type": "toast", "text": "当前无可撤销的删除记录"})
                return
            try:
                meta = restore_deleted_session(sid, seam_home=self.seam_home)
                self._last_deleted = None
                self.notice = f"已恢复会话: {meta['title'][:20]}"
                items = self._get_recent_sessions(force=True, limit=200)
                await self._send_cmd({"type": "sessions_list", "sessions": items})
                await self._push_hud_state()
            except Exception as exc:
                await self._send_cmd({"type": "toast", "text": str(exc)})
        elif name == "command" and arg:
            await self._handle_sidebar_command(arg)

    async def _handle_sidebar_command(self, raw: str) -> None:
        parts = raw.strip().split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("new-part", "rotate", "handoff"):
            await self._handle_action("new_part", "")
        elif cmd in ("new", "new-session"):
            await self._handle_action("new_session", "")
        elif cmd == "goal":
            if not rest:
                await self._handle_action("toggle_goal", "")
            else:
                await self._handle_action("set_goal", rest)
        elif cmd == "undo":
            await self._handle_action("undo_delete", rest)
        elif cmd in ("auto", "max-auto") and rest:
            rl = rest.strip().lower()
            if rl in ("inf", "unlimited", "infinity", "∞", "无上限", "无限", "-1"):
                self.max_auto_rollovers = -1
                self.auto_enabled = True
                self._save_prefs()
                self.notice = "连续续接上限 → ∞ (无上限)"
                await self._push_hud_state()
            elif rl.isdigit():
                self.max_auto_rollovers = max(0, int(rl))
                self.auto_enabled = self.max_auto_rollovers != 0
                self._save_prefs()
                self.notice = f"连续续接上限 → {self._auto_max_label()}"
                await self._push_hud_state()
        elif cmd in ("calls", "soft-calls") and rest.isdigit():
            self.thresholds = self._thresholds_from_soft(int(rest), self.thresholds.soft_tokens)
            self._save_prefs()
            self.notice = f"换段轮次水位 → {self.thresholds.soft_calls} 轮"
            await self._push_hud_state()
        elif cmd in ("tokens", "ctx", "soft-tokens"):
            cleaned = rest.lower().rstrip("k")
            if cleaned.isdigit():
                val = int(cleaned)
                if val < 1000:
                    val *= 1000
                self.thresholds = self._thresholds_from_soft(self.thresholds.soft_calls, val)
                self._save_prefs()
                self.notice = f"上下文水位 → {self.thresholds.soft_tokens // 1000}K"
                await self._push_hud_state()
        elif cmd in ("dlp", "dlp-guard"):
            if rest.lower() in ("on", "true", "1"):
                self.dlp_guard = True
            elif rest.lower() in ("off", "false", "0"):
                self.dlp_guard = False
            else:
                self.dlp_guard = not self.dlp_guard
            if self.proxy is not None:
                self.proxy.set_dlp_guard(self.dlp_guard)
            self._save_prefs()
            self.notice = f"实时脱敏: {'ON' if self.dlp_guard else 'OFF'}"
            await self._push_hud_state()
        elif cmd == "rename" and rest and self.store is not None:
            self.session_title = self.store.set_title(rest)
            self.notice = f"已重命名: {self.session_title}"
            await self._push_hud_state()
        elif cmd in ("delete", "rm") and rest:
            await self._handle_action("delete_session", rest)
        elif cmd in ("clean", "prune"):
            await self._handle_action("prune_empty", "")
        elif cmd in ("resume", "switch") and rest:
            await self._resume_session_by_query(rest)
        elif cmd == "help":
            await self._send_cmd(
                {
                    "type": "toast",
                    "text": "指令: goal <目标|off> | auto <N> | calls <N> | tokens <K> | undo | dlp on/off | rename <名> | new-part | home",
                }
            )
        else:
            await self._send_cmd({"type": "toast", "text": f"未知指令 :{cmd}（输 help 查看）"})

    async def _resume_session_by_query(self, query: str) -> None:
        meta, req_part = find_session_globally(
            query, seam_home=self.seam_home, preferred_cwd=self.cwd, include_legacy=False
        )
        if meta is None:
            await self._send_cmd({"type": "toast", "text": f"找不到会话: {query}"})
            return
        raw_eng = str(meta.get("engine") or "codex")
        eng: EngineName = raw_eng if raw_eng in ("codex", "claude", "gemini") else "codex"  # type: ignore[assignment]
        await self._launch_engine_workspace(eng, resume_session_id=meta["session_id"], resume_part=req_part)

    async def _launch_engine_workspace(
        self,
        engine: EngineName,
        *,
        resume_session_id: str | None = None,
        resume_part: int | None = None,
    ) -> None:
        assert self.proxy is not None
        if self.store is not None:
            self._sync_native_jsonl_metadata()
            self._persist_active_part(status="active")
            self._persist_session_settings()
            self.store.release_ownership()
            self.store.cleanup_if_empty()

        self.engine = engine
        self.proxy.engine = engine
        self.session_model = self._default_model_for(engine)
        self.session_effort = self._default_effort_for(engine)
        self._launched_model = self.session_model
        self._launched_effort = self.session_effort
        self._sidebar_model_override = False
        self.goal_enabled = self.initial_goal_enabled
        self.pinned_goal = self.initial_pinned_goal
        self.last_rollover_summary = None
        self.auto_used = 0
        self._consecutive_error_recoveries = 0
        self._hard_stop_triggered = False
        self._second_turn_sent = False
        self._second_turn_baseline_calls = None
        self._second_turn_saw_busy = False
        self._closing_handoff_reason = ""
        self._closing_handoff_is_auto = True
        self._closing_allow_complete = False
        self._closing_interrupt_in_progress = False
        self._pending_safe_stop = None
        self._cooldown_resume_at = 0.0
        self._cooldown_label = ""
        self._cooldown_reason = ""
        self._cooldown_retries_on_part = 0
        self._early_verify_turn_sent = False
        self._part_confirmed_complete = False
        self._confirmed_complete_turn_floor = 0
        self._last_user_input_ts = 0.0
        self._last_jsonl_summary = None
        self._jsonl_cache_key = None
        self.part_user_turns = 0
        self._part_auto_user_turns = 0
        self.notice = ""
        self.proxy.reset_part_telemetry()
        self._invalidate_sessions_cache()

        target_cwd = self.cwd
        resume_native_tid: str | None = None
        visible_prompt: str | None = None
        handoff_for_spawn: HandoffPacket | None = None
        restored_scrollback: list[str] = []

        if resume_session_id:
            meta, parsed_p = find_session_globally(
                resume_session_id, seam_home=self.seam_home, include_legacy=False
            )
            if meta is not None:
                if meta.get("cwd") and Path(meta["cwd"]).is_dir():
                    target_cwd = Path(meta["cwd"]).resolve()
                self.store = SessionStore(
                    cwd=target_cwd,
                    engine=engine,
                    seam_home=self.seam_home,
                    session_id=meta["session_id"],
                    lazy=False,
                )
                self.store.claim_ownership()
                st = self.store.load_state()
                self.session_title = str(st.get("title") or "新会话")
                # Restore per-session model, effort, Goal mode, pinned_goal & last rollover feed!
                if st.get("model"):
                    self.session_model = str(st["model"])
                if st.get("effort"):
                    self.session_effort = str(st["effort"])
                self._restore_session_settings(st)
                if isinstance(st.get("last_rollover_summary"), dict):
                    self.last_rollover_summary = st["last_rollover_summary"]
                restored_scrollback = self.store.read_scrollback_lines()

                parts = [p for p in (st.get("parts") or []) if isinstance(p, dict)]
                self._last_handoff = self.store.load_latest_handoff()
                req_p = resume_part or parsed_p
                if parts:
                    latest = parts[-1]
                    latest_idx = int(latest.get("part_index") or len(parts))
                    if req_p is not None and req_p != latest_idx:
                        pkt = self.store.load_handoff_for_part(req_p) or self._last_handoff
                        self.part_index = latest_idx + 1
                        if pkt is not None:
                            handoff_for_spawn = pkt
                            visible_prompt = build_visible_continuation_phrase(
                                pkt, pinned_goal=self._active_pinned_goal()
                            )
                    elif latest.get("status") == "active" and latest.get("thread_id"):
                        self.part_index = latest_idx
                        tid_cand = str(latest["thread_id"])
                        if not tid_cand.startswith("pending_"):
                            resume_native_tid = tid_cand
                        self.part_user_turns = int(latest.get("user_turns") or 0)
                        self._part_auto_user_turns = int(latest.get("auto_user_turns") or 0)
                        if resume_native_tid:
                            for key in ("api_calls", "child_calls", "child_input_tokens", "child_output_tokens",
                                        "last_input_tokens", "last_cached_tokens", "total_input_tokens",
                                        "total_cached_tokens", "total_output_tokens"):
                                setattr(self.proxy.telemetry, key, int(latest.get(key) or 0))
                    else:
                        self.part_index = latest_idx + 1
                        pkt = self.store.load_handoff_for_part(latest_idx) or self._last_handoff
                        if pkt is not None:
                            handoff_for_spawn = pkt
                            visible_prompt = build_visible_continuation_phrase(
                                pkt, pinned_goal=self._active_pinned_goal()
                            )
                else:
                    self.part_index = 1
            else:
                self.store = SessionStore(cwd=target_cwd, engine=engine, seam_home=self.seam_home, lazy=True)
                self.part_index = 1
                self.session_title = "新会话"
        else:
            self.store = SessionStore(cwd=target_cwd, engine=engine, seam_home=self.seam_home, lazy=True)
            self.part_index = 1
            self.session_title = "新会话"
            self._last_handoff = None

        await self._send_cmd({"type": "load_scrollback", "lines": restored_scrollback})
        await self._spawn_native_pty(
            cwd=target_cwd,
            resume_native_id=resume_native_tid,
            visible_prompt=visible_prompt,
            handoff_packet=handoff_for_spawn,
            seamless_swap=False,
        )

    async def _branch_from_part(self, part_index: int) -> None:
        if self.store is None:
            return
        await self._launch_engine_workspace(
            self.engine, resume_session_id=self.store.session_id, resume_part=part_index
        )

    async def _spawn_native_pty(
        self,
        *,
        cwd: Path,
        resume_native_id: str | None = None,
        visible_prompt: str | None = None,
        handoff_packet: HandoffPacket | None = None,
        seamless_swap: bool = False,
        divider_label: str = "",
    ) -> None:
        assert self.store is not None
        self._bound_jsonl_path = None
        self._hard_stop_triggered = False
        self._second_turn_sent = False
        self._second_turn_baseline_calls = None
        self._second_turn_saw_busy = False
        self._closing_handoff_reason = ""
        self._closing_handoff_is_auto = True
        self._closing_allow_complete = False
        self._closing_interrupt_in_progress = False
        self._pending_safe_stop = None
        self._cooldown_resume_at = 0.0
        self._cooldown_label = ""
        self._cooldown_reason = ""
        self._cooldown_retries_on_part = 0
        self._early_verify_turn_sent = False
        self._part_confirmed_complete = False
        self._confirmed_complete_turn_floor = 0
        self._last_user_input_ts = 0.0
        self._last_jsonl_summary = None
        self._jsonl_cache_key = None
        self._launched_model = self.session_model
        self._launched_effort = self.session_effort
        self._sidebar_model_override = False
        if visible_prompt:
            self.part_user_turns = 1
            self._part_auto_user_turns = 1
        elif not resume_native_id:
            self.part_user_turns = 0
            self._part_auto_user_turns = 0

        fresh_uuid = (
            str(uuid.uuid4())
            if (self.engine == "claude" and not resume_native_id)
            else None
        )
        self.native_thread_id = resume_native_id or fresh_uuid or ""

        spec = self._build_native_spawn_spec(
            self.engine,
            cwd=cwd,
            model=self.session_model,
            effort=self.session_effort,
            resume_native_id=resume_native_id,
            fresh_session_uuid=fresh_uuid,
            visible_prompt=visible_prompt,
            handoff_packet=handoff_packet,
        )
        if spec is None:
            message = self.gemini_bin.source if self.engine == "gemini" else f"未找到本机 {self.engine} 可执行文件"
            await self._send_cmd({"type": "toast", "text": message})
            return
        self._engine_home = Path(spec["engine_home"])
        self._pre_spawn_jsonls = {
            str(p.absolute() if self.engine == "codex" else p.resolve()).lower()
            for p in list_native_jsonls(self.engine, self._engine_home)
        }
        self._persist_active_part(status="active")
        self._persist_session_settings()
        await self._send_cmd(
            {
                "type": "spawn_pty",
                "engine": self.engine,
                "session_id": self.store.session_id,
                "part_index": self.part_index,
                "program": spec["program"],
                "args": spec["args"],
                "cwd": spec["cwd"],
                "env": spec["env"],
                "initial_input": None,
                "seamless_swap": seamless_swap,
                "divider_label": divider_label,
            }
        )
        await self._push_hud_state()

    def _sync_native_jsonl_metadata(self) -> tuple[str | None, list[dict[str, str]]]:
        if self._engine_home is None:
            return None, []
        if self.engine == "gemini":
            summary = opencode_summary(self._engine_home, self.store.cwd if self.store else self.cwd,
                                       self.native_thread_id)
            self._last_jsonl_summary = summary
            if not summary:
                return self.native_thread_id or None, []
            return self._sync_summary(summary)
        # Resumed and verified threads stay pinned, even when helper requests arrive later.
        if self.engine == "codex" and not self.native_thread_id and not self._bound_jsonl_path:
            if self.proxy is None:
                return None, []
            t = self.proxy.telemetry
            observed = set(t.observed_thread_ids)
            if t.observed_thread_id:
                observed.add(t.observed_thread_id)
            match = match_codex_rollout(
                self._engine_home, observed, self._pre_spawn_jsonls, self.store.cwd if self.store else self.cwd,
            )
            if not match:
                return None, []
            self.native_thread_id, self._bound_jsonl_path = match
            self._jsonl_cache_key = None
        jpath = self._bound_jsonl_path
        if jpath is None or not jpath.is_file():
            jpath = find_latest_native_jsonl(
                self.engine,
                self._engine_home,
                exclude_paths=None if self.native_thread_id else self._pre_spawn_jsonls,
                expected_session_id=self.native_thread_id or None,
                expected_cwd=self.store.cwd if self.store else self.cwd,
            )
            if jpath is not None:
                self._bound_jsonl_path = jpath
                self._jsonl_cache_key = None
        if jpath is None:
            return self.native_thread_id or None, []

        # Fast mtime/size cache so full-file scanning costs ~0ms when JSONL hasn't changed
        try:
            st = jpath.stat()
            cache_key = (str(jpath), st.st_mtime_ns, st.st_size)
        except OSError:
            cache_key = None
        if cache_key and cache_key == self._jsonl_cache_key and self._last_jsonl_summary is not None:
            summary = self._last_jsonl_summary
        else:
            summary = parse_native_jsonl_summary(self.engine, jpath)
            self._last_jsonl_summary = summary
            self._jsonl_cache_key = cache_key

        return self._sync_summary(summary)

    def _sync_summary(self, summary: NativeJsonlSummary) -> tuple[str | None, list[dict[str, str]]]:
        if summary.session_id and not self.native_thread_id:
            self.native_thread_id = summary.session_id
        user_count = summary.total_user_turns
        if user_count > self.part_user_turns:
            self.part_user_turns = user_count
            # A genuine new human turn AFTER closing confirmation re-enables auto-rollover cleanly!
            if self._part_confirmed_complete and user_count > self._confirmed_complete_turn_floor:
                self._part_confirmed_complete = False
            # Real human prompt resets consecutive auto-rollover counter & error circuit breaker!
            if user_count > self._part_auto_user_turns:
                self._on_user_turn()
        if self.store is not None and (
            self.session_title in ("", "新会话") or is_synthetic_user_preamble(self.session_title)
        ):
            if summary.first_user_prompt and not is_synthetic_user_preamble(summary.first_user_prompt):
                self.session_title = self.store.set_title(summary.first_user_prompt, only_if_default=False)
                self._invalidate_sessions_cache()
        return summary.session_id or self.native_thread_id or None, summary.entries

    def _on_user_turn(self) -> None:
        self._consecutive_error_recoveries = 0
        if self.auto_used > 0:
            self.auto_used = 0
            self.notice = "检测到真人新指令，连续自动续接计数已清零"
            self._persist_session_settings()

    def _save_part_handoff(self, reason: str, status: str) -> HandoffPacket:
        """Save the current part even when switching terminals is not possible."""
        assert self.store is not None
        old_part = self.part_index
        # Force fresh full-file JSONL parse so we capture the closing AI's very last <handoff_packet>!
        self._jsonl_cache_key = None
        sid, entries = self._sync_native_jsonl_metadata()
        summary = self._last_jsonl_summary
        tpath: str | None = None
        first_user = summary.first_user_prompt if summary else ""
        if not first_user and self.session_title not in ("", "新会话"):
            first_user = self.session_title
        last_user = summary.last_user_prompt if summary else ""
        last_asst = summary.last_assistant_text if summary else ""
        mined_cmds = summary.recent_commands if summary else []
        mined_files = summary.touched_files if summary else []

        if entries:
            md, _ = render_sanitized_transcript(
                part_index=old_part,
                engine=self.engine,
                thread_id=sid or self.native_thread_id or f"part-{old_part}",
                reason=reason,
                entries=entries,
            )
            tpath = str(self.store.save_transcript(old_part, md))

        pkt = extract_or_synthesize_handoff(
            part_index=old_part,
            status=status,
            reason=reason,
            agent_text=last_asst,
            cwd=self.store.cwd,
            commands=mined_cmds,
            file_changes=[],
            last_user_prompt=last_user,
            first_user_prompt=first_user,
            touched_files=mined_files,
            transcript_path=tpath,
            previous_handoff=self._last_handoff,
        )
        if pkt.synthesized:
            existing = self.store.load_handoff_for_part(old_part)
            if existing and not existing.synthesized:
                return existing
        pkt.snapshot = self._handoff_snapshot()
        self.store.save_handoff(pkt)
        return pkt

    def _handoff_snapshot(self) -> str:
        return ""

    async def _can_archive_part(self, reason: str, is_auto: bool) -> bool:
        return True

    async def _rollover_native_part(
        self,
        *,
        reason: str,
        is_auto: bool,
        send_esc_first: bool = False,
        settle_delay: float = 0.0,
    ) -> None:
        async with self._rolling_lock:
            if self.store is None or self.proxy is None:
                return
            old_part = self.part_index
            self.stage = "rolling"
            self.notice = f"正在后台预热 Part {old_part + 1}…"
            await self._push_hud_state()

            if send_esc_first and self.proxy.telemetry.in_flight == 0:
                await self._send_cmd({"type": "send_pty_input", "text": "\x1b"})
            if settle_delay > 0:
                await asyncio.sleep(settle_delay)

            if not await self._can_archive_part(reason, is_auto):
                return
            status = "error_recovery" if "400" in reason else ("hard_stop" if send_esc_first else ("clean" if is_auto else "manual"))
            pkt = self._save_part_handoff(reason, status)
            self._last_handoff = pkt
            self._persist_active_part(status="archived", reason=reason)

            if is_auto:
                self.auto_used += 1
            self.part_index = old_part + 1
            self.native_thread_id = ""
            self._bound_jsonl_path = None
            self._last_jsonl_summary = None
            self._jsonl_cache_key = None
            self._second_turn_sent = False
            self._second_turn_baseline_calls = None
            self._second_turn_saw_busy = False
            self._hard_stop_triggered = False
            self._closing_allow_complete = False
            self._pending_safe_stop = None
            self._cooldown_resume_at = 0.0
            self._cooldown_label = ""
            self._cooldown_reason = ""
            self._cooldown_retries_on_part = 0
            self._early_verify_turn_sent = False
            self._part_confirmed_complete = False
            self._confirmed_complete_turn_floor = 0
            self.proxy.reset_part_telemetry()

            # Use the closing AI's genuine `<opening_line>` directly; full XML rides invisibly in developer_instructions!
            visible_phrase = build_visible_continuation_phrase(
                pkt, pinned_goal=self._active_pinned_goal()
            )
            self.last_rollover_summary = {
                "from_part": old_part,
                "to_part": self.part_index,
                "reason": reason,
                "visible_phrase": visible_phrase,
                "goal": self._active_pinned_goal() or pkt.goal,
                "next_actions": pkt.next_actions,
                "raw_xml": pkt.raw_xml,
                "redacted_rules": pkt.redacted_rules,
                "synthesized": pkt.synthesized,
            }
            self._persist_session_settings()

            self.stage = "idle"
            self.notice = (
                f"已无感切入 Part {self.part_index}（AI亲写交接）"
                if not pkt.synthesized
                else f"已切入 Part {self.part_index}（兜底轨迹提取）"
            )
            await self._spawn_native_pty(
                cwd=self.store.cwd,
                resume_native_id=None,
                visible_prompt=visible_phrase,
                handoff_packet=pkt,
                seamless_swap=True,
                divider_label=f"Part {old_part} → Part {self.part_index} · 上下文已刷新",
            )

    def _persist_active_part(self, *, status: str, reason: str | None = None) -> None:
        if self.store is None or self.proxy is None:
            return
        t = self.proxy.telemetry
        if (t.api_calls == 0 and status == "active" and self.session_title in ("", "新会话")
                and not (self.engine == "gemini" and self.native_thread_id)):
            return
        self.store.record_part(
            {
                "part_index": self.part_index,
                "thread_id": self.native_thread_id or f"pending_p{self.part_index}",
                "engine": self.engine,
                "user_turns": self.part_user_turns,
                "auto_user_turns": self._part_auto_user_turns,
                "api_calls": t.api_calls,
                "child_calls": t.child_calls,
                "child_input_tokens": t.child_input_tokens,
                "child_output_tokens": t.child_output_tokens,
                "last_input_tokens": t.last_input_tokens,
                "last_cached_tokens": t.last_cached_tokens,
                "total_input_tokens": t.total_input_tokens,
                "total_cached_tokens": t.total_cached_tokens,
                "total_output_tokens": t.total_output_tokens,
                "redacted_count": t.redacted_hits_total,
                "status": status,
                **({"reason": reason} if reason else {}),
            }
        )

    async def _push_hud_state(self) -> None:
        if self.proxy is None or self.store is None:
            return
        t = self.proxy.telemetry
        lin = self.store.get_lineage()
        chain = [
            {
                "part_index": int(p.get("part_index") or 0),
                "thread_id": str(p.get("thread_id") or ""),
                "status": str(p.get("status") or "archived"),
                "api_calls": int(p.get("api_calls") or 0),
            }
            for p in (lin.get("parts") or [])
        ]
        if not any(c["part_index"] == self.part_index for c in chain):
            chain.append(
                {
                    "part_index": self.part_index,
                    "thread_id": self.native_thread_id,
                    "status": "active",
                    "api_calls": t.api_calls,
                }
            )
        recent = self._get_recent_sessions(limit=20)
        elapsed = int(time.monotonic() - self._active_since) if self.stage == "running" and self._active_since else 0
        undo_info = (
            {"session_id": self._last_deleted["session_id"], "title": self._last_deleted["title"]}
            if self._last_deleted and time.time() < float(self._last_deleted.get("until") or 0)
            else None
        )
        await self._send_cmd(
            {
                "type": "hud_update",
                "engine": self.engine,
                "session_id": self.store.session_id,
                "title": self.session_title,
                "part_index": self.part_index,
                "part_user_turns": self.part_user_turns,
                "stage": self.stage,
                "api_calls": t.api_calls,
                "soft_calls": self.thresholds.soft_calls,
                "input_tokens": t.last_input_tokens,
                "soft_tokens": self.thresholds.soft_tokens,
                "cache_pct": int(round(t.cache_hit_rate * 100)) if t.cache_hit_rate is not None else None,
                "auto_enabled": self.auto_enabled,
                "guard_two_turns": self.guard_two_turns,
                "auto_used": self.auto_used,
                "auto_max": self.max_auto_rollovers,
                "dlp_guard": self.dlp_guard,
                "redacted_hits": t.redacted_hits_total,
                "ws_connected": t.ws_connected,
                "model": self.session_model,
                "effort": self.session_effort,
                "goal_enabled": self.goal_enabled,
                "pinned_goal": self.pinned_goal,
                "last_rollover_summary": self.last_rollover_summary,
                "undo_deleted": undo_info,
                "parts_chain": chain,
                "recent_sessions": recent,
                "notice": self.notice,
                "elapsed_sec": elapsed,
            }
        )
