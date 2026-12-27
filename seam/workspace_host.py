"""Python supervisor bridging Loopback DLP Proxy + Native JSONL Watcher + Live Dual-Native Split Host IPC."""

from __future__ import annotations

import asyncio
import json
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
    discover_seam_host_command,
)
from .handoff import (
    HandoffPacket,
    build_continuation_prompt,
    build_dlp_guard_instructions,
    extract_or_synthesize_handoff,
    find_latest_native_jsonl,
    list_native_jsonls,
    parse_native_jsonl_entries,
    render_sanitized_transcript,
)
from .isolation import (
    SeamCredentials,
    build_isolated_env,
    default_seam_home,
    load_credentials,
    provision_claude_home,
    provision_codex_home,
    save_credentials,
)
from .proxy import SeamLoopbackProxy
from .store import (
    SessionStore,
    delete_session_globally,
    find_session_globally,
    list_all_sessions,
    prune_empty_sessions,
)

_MODELS_CYCLE = ("gpt-6.3-astra", "gpt-6.2-sol")
_EFFORTS_CYCLE = ("medium", "high", "xhigh")
_IDLE_SETTLE_SECS = 3.5
_MAX_CLI_PROMPT_CHARS = 3600


class WorkspaceSupervisor:
    """Drives the loopback proxy + dual-native ConPTY launcher + clickable vertical sidebar dock."""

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
    ) -> None:
        self.cwd = cwd.resolve()
        self.seam_home = (seam_home or default_seam_home()).resolve()
        self.initial_engine = initial_engine
        self.resume_query = resume_query

        prefs = self._load_prefs()
        self.dlp_guard = bool(prefs.get("dlp_guard", True)) if dlp_guard else False
        self.auto_enabled = bool(prefs.get("auto_enabled", True))
        soft_calls = int(prefs.get("soft_calls", 85))
        soft_tokens = int(prefs.get("soft_tokens", 215_000))
        if thresholds is not None:
            self.thresholds = thresholds.normalized()
        else:
            self.thresholds = self._thresholds_from_soft(soft_calls, soft_tokens)

        if max_auto_rollovers is not None:
            self.max_auto_rollovers = max(0, min(20, max_auto_rollovers))
        else:
            self.max_auto_rollovers = max(0, min(20, int(prefs.get("max_auto_rollovers", 5))))

        self.creds: SeamCredentials = load_credentials(self.seam_home)
        self.codex_bin = discover_codex_binary()
        self.claude_bin = discover_claude_binary()

        self.proxy: SeamLoopbackProxy | None = None
        self.store: SessionStore | None = None
        self.engine: EngineName = initial_engine or "codex"
        self.part_index: int = 1
        self.native_thread_id: str = ""
        self.session_title: str = "新会话"
        self.auto_used: int = 0
        self.stage: str = "idle"
        self.notice: str = ""
        self._active_since: float = 0.0
        self._last_jsonl_sync: float = 0.0
        self._consecutive_error_recoveries: int = 0
        self._hard_stop_triggered: bool = False
        self._rolling_lock = asyncio.Lock()
        self._last_handoff: HandoffPacket | None = None
        self._engine_home: Path | None = None
        self._bound_jsonl_path: Path | None = None
        self._pre_spawn_jsonls: set[str] = set()
        self._dual_claude_uuid: str = ""
        self._dual_codex_pre_jsonls: set[str] = set()

        self._ipc_writer: asyncio.StreamWriter | None = None
        self._ipc_server: asyncio.AbstractServer | None = None
        self._hud_task: asyncio.Task[None] | None = None
        self._host_proc: subprocess.Popen[bytes] | None = None

    @staticmethod
    def _thresholds_from_soft(soft_calls: int, soft_tokens: int) -> HandoffThresholds:
        sc = max(25, min(92, soft_calls))
        st = max(100_000, min(235_000, soft_tokens))
        return HandoffThresholds(
            idle_prerotate_calls=max(5, sc - 10),
            idle_prerotate_tokens=max(80_000, st - 30_000),
            soft_calls=sc,
            soft_tokens=st,
            hard_calls=min(96, sc + 8),
            hard_tokens=min(244_000, st + 20_000),
            no_extra_call_calls=min(98, sc + 12),
            no_extra_call_tokens=min(247_000, st + 28_000),
        ).normalized()

    def _prefs_path(self) -> Path:
        return self.seam_home / "prefs.json"

    def _load_prefs(self) -> dict[str, Any]:
        p = self._prefs_path()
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
                    "max_auto_rollovers": self.max_auto_rollovers,
                    "soft_calls": self.thresholds.soft_calls,
                    "soft_tokens": self.thresholds.soft_tokens,
                    "dlp_guard": self.dlp_guard,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    async def run(self) -> int:
        host_cmd = discover_seam_host_command()
        if not host_cmd:
            raise RuntimeError(
                "未找到分屏宿主（请确保 D:\\seam\\host-node 已安装依赖，或已编译 seam-host.exe）。"
            )

        self.proxy = SeamLoopbackProxy(
            self.creds,
            dlp_guard=self.dlp_guard,
            on_telemetry=lambda _t: self._schedule_hud_push(),
            on_upstream_error=self._on_proxy_error,
            on_redact=self._on_proxy_redact,
        )
        await self.proxy.start()

        self._ipc_server = await asyncio.start_server(self._handle_ipc_client, "127.0.0.1", 0)
        ipc_port = int(self._ipc_server.sockets[0].getsockname()[1])

        self._hud_task = asyncio.create_task(self._hud_ticker())
        self._host_proc = subprocess.Popen(
            [*host_cmd, "--ipc", f"127.0.0.1:{ipc_port}"],
            cwd=str(self.cwd),
        )

        loop = asyncio.get_running_loop()
        exit_code = await loop.run_in_executor(None, self._host_proc.wait)
        await self.close()
        return int(exit_code or 0)

    async def close(self) -> None:
        if self._hud_task and not self._hud_task.done():
            self._hud_task.cancel()
        if self.store is not None:
            self._sync_native_jsonl_metadata()
            self._persist_active_part(status="active")
            self.store.release_ownership()
            self.store.cleanup_if_empty()
        if self._ipc_server is not None:
            self._ipc_server.close()
            await self._ipc_server.wait_closed()
        if self.proxy is not None:
            await self.proxy.stop()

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

    def _on_proxy_redact(self, hits: list[str]) -> None:
        self.notice = f"实时脱敏已洗净 {len(hits)} 处敏感字面量"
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
            self.notice = f"上游拦截({limit_reason})，正在脱敏切新段…"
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
            self.notice = f"上游 HTTP {status_code}"
            self._schedule_hud_push()

    async def _hud_ticker(self) -> None:
        """Monitors proxy telemetry, true idle settle, hard ceiling safety, and live JSONL sync."""
        try:
            while True:
                await asyncio.sleep(0.5)
                if self.store is None or self.proxy is None:
                    continue
                now = time.time()
                t = self.proxy.telemetry

                # Periodic live JSONL sync (every 2s) so title + native thread_id persist immediately!
                if now - self._last_jsonl_sync >= 2.0:
                    self._last_jsonl_sync = now
                    self._sync_native_jsonl_metadata()
                    if t.api_calls > 0 or self.native_thread_id:
                        self._persist_active_part(status="active")

                busy = (t.in_flight > 0) or (
                    t.last_response_has_tool_call and (now - t.last_activity_ts) < 25.0
                )
                if busy:
                    if self.stage != "running" and self.stage != "rolling":
                        self.stage = "running"
                        self._active_since = time.monotonic()
                elif self.stage == "running":
                    self.stage = "idle"
                    self._sync_native_jsonl_metadata()
                    self._persist_active_part(status="active")

                if self.stage != "rolling" and self.auto_enabled and not self._rolling_lock.locked():
                    # 1. Hard safety ceiling (93 calls / 235K): interrupt runaway loop safely via Esc then rollover!
                    hit_hard = (
                        t.api_calls >= self.thresholds.hard_calls
                        or t.last_input_tokens >= self.thresholds.hard_tokens
                    )
                    if hit_hard and not self._hard_stop_triggered:
                        self._hard_stop_triggered = True
                        reason = (
                            f"hard_calls={t.api_calls}/{self.thresholds.hard_calls}"
                            if t.api_calls >= self.thresholds.hard_calls
                            else f"hard_ctx={t.last_input_tokens // 1000}K/{self.thresholds.hard_tokens // 1000}K"
                        )
                        if self.auto_used < self.max_auto_rollovers:
                            self.notice = f"达硬保护水位({reason})，优雅中断并无感换段…"
                            asyncio.create_task(
                                self._rollover_native_part(
                                    reason=reason,
                                    is_auto=True,
                                    send_esc_first=True,
                                    settle_delay=2.0,
                                )
                            )
                        else:
                            self.notice = f"已达连续上限({self.max_auto_rollovers})，请点 [立即换段]"

                    # 2. Soft watermark (85 calls / 215K): ONLY rollover after TRUE idle settle (never mid-tool!)
                    hit_soft = (
                        t.api_calls >= self.thresholds.soft_calls
                        or t.last_input_tokens >= self.thresholds.soft_tokens
                    )
                    truly_idle = (
                        t.in_flight == 0
                        and not t.last_response_has_tool_call
                        and t.last_activity_ts > 0
                        and (now - t.last_activity_ts) >= _IDLE_SETTLE_SECS
                    )
                    if hit_soft and truly_idle:
                        reason = (
                            f"calls={t.api_calls}/{self.thresholds.soft_calls}"
                            if t.api_calls >= self.thresholds.soft_calls
                            else f"ctx={t.last_input_tokens // 1000}K/{self.thresholds.soft_tokens // 1000}K"
                        )
                        if self.auto_used < self.max_auto_rollovers:
                            asyncio.create_task(self._rollover_native_part(reason=reason, is_auto=True))
                        else:
                            self.notice = f"已达连续续接上限({self.max_auto_rollovers})，点右侧 [立即换段]"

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
        resume_native_id: str | None = None,
        fresh_session_uuid: str | None = None,
        initial_prompt: str | None = None,
    ) -> dict[str, Any] | None:
        assert self.proxy is not None
        prompt_arg: str | None = None
        if initial_prompt and initial_prompt.strip():
            p_clean = initial_prompt.strip()
            if len(p_clean) > _MAX_CLI_PROMPT_CHARS:
                p_clean = p_clean[: _MAX_CLI_PROMPT_CHARS - 60] + "\n...(完整内容请按需读脱敏轨迹文件)"
            prompt_arg = p_clean

        if engine == "codex":
            if not self.codex_bin.executable:
                return None
            ch, extra_env = provision_codex_home(
                proxy_port=self.proxy.port,
                creds=self.creds,
                seam_home=self.seam_home,
                trust_cwd=cwd,
                disable_auto_compact=True,
            )
            env = build_isolated_env(extra_env)
            args: list[str] = []
            if resume_native_id:
                args.append("resume")
            args.append("--dangerously-bypass-approvals-and-sandbox")
            args.extend(["-c", "model_auto_compact_token_limit=9999999"])
            if self.dlp_guard:
                args.extend(
                    ["-c", f"developer_instructions={json.dumps(build_dlp_guard_instructions(), ensure_ascii=False)}"]
                )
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
                "model": f"{self.creds.codex_model} ({self.creds.codex_effort})",
            }

        if not self.claude_bin.executable:
            return None
        clh, extra_env = provision_claude_home(
            proxy_port=self.proxy.port,
            creds=self.creds,
            seam_home=self.seam_home,
            trust_cwd=cwd,
            disable_auto_compact=True,
        )
        env = build_isolated_env(extra_env)
        args = ["--dangerously-skip-permissions", "--model", self.creds.claude_model]
        if self.dlp_guard:
            args.extend(["--append-system-prompt", build_dlp_guard_instructions()])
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
            "model": self.creds.claude_model,
        }

    async def _push_dual_native_launcher(self) -> None:
        """Spawn BOTH real native Codex (left) and real native Claude Code (right) side by side (0 API calls)."""
        codex_home = self.seam_home / "codex_home"
        self._dual_codex_pre_jsonls = {
            str(p.resolve()).lower() for p in list_native_jsonls("codex", codex_home)
        }
        self._dual_claude_uuid = str(uuid.uuid4())

        codex_spec = self._build_native_spawn_spec("codex", cwd=self.cwd)
        claude_spec = self._build_native_spawn_spec(
            "claude", cwd=self.cwd, fresh_session_uuid=self._dual_claude_uuid
        )
        all_sessions = list_all_sessions(self.seam_home, include_legacy=False)[:12]
        await self._send_cmd(
            {
                "type": "spawn_dual_launcher",
                "cwd": str(self.cwd),
                "codex": codex_spec,
                "claude": claude_spec,
                "recent_sessions": all_sessions,
            }
        )

    async def _dispatch_ui_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        if etype == "ready":
            if self.resume_query:
                await self._resume_session_by_query(self.resume_query)
            elif self.initial_engine in ("codex", "claude"):
                await self._launch_engine_workspace(self.initial_engine, resume_session_id=None)
            else:
                await self._push_dual_native_launcher()
        elif etype == "adopt_engine":
            eng = str(ev.get("engine") or "codex")
            if eng in ("codex", "claude"):
                await self._adopt_running_engine(eng)  # type: ignore[arg-type]
        elif etype == "select_engine":
            eng = str(ev.get("engine") or "codex")
            if eng in ("codex", "claude"):
                await self._launch_engine_workspace(
                    eng,  # type: ignore[arg-type]
                    resume_session_id=ev.get("resume_session_id"),
                )
        elif etype == "action":
            name = str(ev.get("name") or "")
            arg = str(ev.get("arg") or "").strip()
            await self._handle_action(name, arg)
        elif etype == "pty_exited":
            if self.store is not None:
                self._sync_native_jsonl_metadata()
                self._persist_active_part(status="active")
                self.store.release_ownership()
                self.store.cleanup_if_empty()
                self.store = None
            await self._push_dual_native_launcher()

    async def _adopt_running_engine(self, engine: EngineName) -> None:
        """Bind session state & vertical HUD immediately to the already-live native CLI from the dual launcher."""
        assert self.proxy is not None
        self.engine = engine
        self.part_index = 1
        self.native_thread_id = self._dual_claude_uuid if engine == "claude" else ""
        self._pre_spawn_jsonls = set(self._dual_codex_pre_jsonls) if engine == "codex" else set()
        self._bound_jsonl_path = None
        self.session_title = "新会话"
        self.auto_used = 0
        self._consecutive_error_recoveries = 0
        self._hard_stop_triggered = False
        self.stage = "idle"
        self.notice = ""
        self._last_handoff = None
        self._engine_home = self.seam_home / ("codex_home" if engine == "codex" else "claude_home")
        self.proxy.reset_part_telemetry()
        self.store = SessionStore(cwd=self.cwd, engine=engine, seam_home=self.seam_home, lazy=True)
        await self._push_hud_state()

    async def _handle_action(self, name: str, arg: str) -> None:
        if name == "new_part":
            self.auto_used = 0
            self._consecutive_error_recoveries = 0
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
        elif name == "adjust_auto":
            delta = int(arg) if arg.lstrip("-+").isdigit() else 0
            self.max_auto_rollovers = max(0, min(20, self.max_auto_rollovers + delta))
            self.auto_enabled = self.max_auto_rollovers > 0
            self._save_prefs()
            self.notice = f"连续自动续接上限 → {self.max_auto_rollovers} 段"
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
            cur = self.creds.codex_model if self.engine == "codex" else self.creds.claude_model
            idx = _MODELS_CYCLE.index(cur) if cur in _MODELS_CYCLE else 0
            nxt = _MODELS_CYCLE[(idx + 1) % len(_MODELS_CYCLE)]
            if self.engine == "codex":
                self.creds.codex_model = nxt
            else:
                self.creds.claude_model = nxt
            save_credentials(self.creds, self.seam_home)
            self.notice = f"模型 → {nxt}（新段/新会话生效）"
            await self._push_hud_state()
        elif name == "cycle_effort":
            cur = self.creds.codex_effort
            idx = _EFFORTS_CYCLE.index(cur) if cur in _EFFORTS_CYCLE else 0
            nxt = _EFFORTS_CYCLE[(idx + 1) % len(_EFFORTS_CYCLE)]
            self.creds.codex_effort = nxt
            save_credentials(self.creds, self.seam_home)
            self.notice = f"推理强度 → {nxt}（新段/新会话生效）"
            await self._push_hud_state()
        elif name == "prune_empty":
            n = prune_empty_sessions(self.seam_home)
            self.notice = f"已清理 {n} 个空会话"
            await self._push_hud_state()
        elif name == "open_sessions":
            items = list_all_sessions(self.seam_home, include_legacy=False)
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
                meta = delete_session_globally(arg, seam_home=self.seam_home)
                self.notice = f"已删除 {meta['session_id']}"
                items = list_all_sessions(self.seam_home, include_legacy=False)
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
        elif cmd in ("auto", "max-auto") and rest.isdigit():
            self.max_auto_rollovers = max(0, min(20, int(rest)))
            self.auto_enabled = self.max_auto_rollovers > 0
            self._save_prefs()
            self.notice = f"连续续接上限 → {self.max_auto_rollovers}"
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
                    "text": "指令: auto <N> | calls <N> | tokens <K> | dlp on/off | rename <名> | new-part | sessions | parts | clean | home",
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
        eng: EngineName = "claude" if meta.get("engine") == "claude" else "codex"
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
            self.store.release_ownership()
            self.store.cleanup_if_empty()

        self.engine = engine
        self.auto_used = 0
        self._consecutive_error_recoveries = 0
        self._hard_stop_triggered = False
        self.notice = ""
        self.proxy.reset_part_telemetry()

        target_cwd = self.cwd
        resume_native_tid: str | None = None
        initial_prompt: str | None = None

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
                            initial_prompt = build_continuation_prompt(pkt, is_auto_rollover=True)
                    elif latest.get("status") == "active" and latest.get("thread_id"):
                        self.part_index = latest_idx
                        tid_cand = str(latest["thread_id"])
                        if not tid_cand.startswith("pending_"):
                            resume_native_tid = tid_cand
                    else:
                        self.part_index = latest_idx + 1
                        pkt = self.store.load_handoff_for_part(latest_idx) or self._last_handoff
                        if pkt is not None:
                            initial_prompt = build_continuation_prompt(pkt, is_auto_rollover=True)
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

        await self._spawn_native_pty(
            cwd=target_cwd,
            resume_native_id=resume_native_tid,
            initial_prompt=initial_prompt,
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
        initial_prompt: str | None = None,
    ) -> None:
        assert self.store is not None
        engine_home = self.seam_home / ("codex_home" if self.engine == "codex" else "claude_home")
        self._pre_spawn_jsonls = {
            str(p.resolve()).lower() for p in list_native_jsonls(self.engine, engine_home)
        }
        self._bound_jsonl_path = None
        self._hard_stop_triggered = False

        fresh_uuid = (
            str(uuid.uuid4())
            if (self.engine == "claude" and not resume_native_id)
            else None
        )
        self.native_thread_id = resume_native_id or fresh_uuid or ""

        spec = self._build_native_spawn_spec(
            self.engine,
            cwd=cwd,
            resume_native_id=resume_native_id,
            fresh_session_uuid=fresh_uuid,
            initial_prompt=initial_prompt,
        )
        if spec is None:
            await self._send_cmd({"type": "toast", "text": f"未找到本机 {self.engine} 可执行文件"})
            return
        self._engine_home = Path(spec["engine_home"])
        self._persist_active_part(status="active")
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
                # Continuation prompt is passed natively via CLI positional arg (zero timing race!)
                "initial_input": None,
            }
        )
        await self._push_hud_state()

    def _sync_native_jsonl_metadata(self) -> tuple[str | None, list[dict[str, str]]]:
        if self._engine_home is None:
            return None, []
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
        if jpath is None:
            return self.native_thread_id or None, []
        sid, entries = parse_native_jsonl_entries(self.engine, jpath)
        if sid and not self.native_thread_id:
            self.native_thread_id = sid
        if self.store is not None and self.session_title in ("", "新会话"):
            for e in entries:
                if e.get("role") == "user" and e.get("text"):
                    self.session_title = self.store.set_title(e["text"], only_if_default=True)
                    break
        return sid or self.native_thread_id or None, entries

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
            self.stage = "rolling"
            await self._push_hud_state()

            if send_esc_first:
                # Gracefully interrupt active native CLI tool loop before snapshotting JSONL
                await self._send_cmd({"type": "send_pty_input", "text": "\x1b"})
            if settle_delay > 0:
                await asyncio.sleep(settle_delay)

            sid, entries = self._sync_native_jsonl_metadata()
            tpath: str | None = None
            last_user = ""
            last_asst = ""
            for e in entries:
                if e.get("role") == "user":
                    last_user = e.get("text", "")
                elif e.get("role") == "assistant":
                    last_asst = e.get("text", "")
            if entries:
                md, _ = render_sanitized_transcript(
                    part_index=self.part_index,
                    engine=self.engine,
                    thread_id=sid or self.native_thread_id or f"part-{self.part_index}",
                    reason=reason,
                    entries=entries,
                )
                tpath = str(self.store.save_transcript(self.part_index, md))

            pkt = extract_or_synthesize_handoff(
                part_index=self.part_index,
                status="error_recovery" if "400" in reason else ("hard_stop" if send_esc_first else ("clean" if is_auto else "manual")),
                reason=reason,
                agent_text=last_asst,
                cwd=self.store.cwd,
                commands=[],
                file_changes=[],
                last_user_prompt=last_user,
                transcript_path=tpath,
                previous_handoff=self._last_handoff,
            )
            self.store.save_handoff(pkt)
            self._last_handoff = pkt
            self._persist_active_part(status="archived", reason=reason)

            if is_auto:
                self.auto_used += 1
            self.part_index += 1
            self.native_thread_id = ""
            self._bound_jsonl_path = None
            self.proxy.reset_part_telemetry()
            cont_prompt = build_continuation_prompt(pkt, is_auto_rollover=True)
            self.stage = "idle"
            self.notice = f"已无感切入 Part {self.part_index}"
            await self._spawn_native_pty(
                cwd=self.store.cwd,
                resume_native_id=None,
                initial_prompt=cont_prompt,
            )

    def _persist_active_part(self, *, status: str, reason: str | None = None) -> None:
        if self.store is None or self.proxy is None:
            return
        t = self.proxy.telemetry
        if t.api_calls == 0 and not self.native_thread_id and status == "active":
            return
        if t.api_calls == 0 and status == "active" and self.session_title in ("", "新会话"):
            # Stay lazy on disk until first real message or call occurs!
            return
        self.store.record_part(
            {
                "part_index": self.part_index,
                "thread_id": self.native_thread_id or f"pending_p{self.part_index}",
                "engine": self.engine,
                "api_calls": t.api_calls,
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
        recent = list_all_sessions(self.seam_home, include_legacy=False)[:20]
        elapsed = int(time.monotonic() - self._active_since) if self.stage == "running" and self._active_since else 0
        cur_model = self.creds.codex_model if self.engine == "codex" else self.creds.claude_model
        await self._send_cmd(
            {
                "type": "hud_update",
                "engine": self.engine,
                "session_id": self.store.session_id,
                "title": self.session_title,
                "part_index": self.part_index,
                "stage": self.stage,
                "api_calls": t.api_calls,
                "soft_calls": self.thresholds.soft_calls,
                "input_tokens": t.last_input_tokens,
                "soft_tokens": self.thresholds.soft_tokens,
                "cache_pct": int(round(t.cache_hit_rate * 100)) if t.cache_hit_rate is not None else None,
                "auto_enabled": self.auto_enabled,
                "auto_used": self.auto_used,
                "auto_max": self.max_auto_rollovers,
                "dlp_guard": self.dlp_guard,
                "redacted_hits": t.redacted_hits_total,
                "ws_connected": t.ws_connected,
                "model": cur_model,
                "effort": self.creds.codex_effort,
                "parts_chain": chain,
                "recent_sessions": recent,
                "notice": self.notice,
                "elapsed_sec": elapsed,
            }
        )
