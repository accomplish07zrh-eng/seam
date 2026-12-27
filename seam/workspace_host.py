"""Python supervisor bridging Loopback DLP Proxy + Native JSONL Watcher + Rust `seam-host.exe` IPC."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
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
)
from .proxy import SeamLoopbackProxy
from .store import (
    SessionStore,
    delete_session_globally,
    find_session_globally,
    list_all_sessions,
    prune_empty_sessions,
)


class WorkspaceSupervisor:
    """Runs the loopback proxy + isolated native CLI launcher + TCP JSON-lines IPC to Rust `seam-host.exe`."""

    def __init__(
        self,
        *,
        cwd: Path,
        seam_home: Path | None = None,
        initial_engine: EngineName | None = None,
        resume_query: str | None = None,
        thresholds: HandoffThresholds | None = None,
        max_auto_rollovers: int = 5,
        dlp_guard: bool = True,
    ) -> None:
        self.cwd = cwd.resolve()
        self.seam_home = (seam_home or default_seam_home()).resolve()
        self.initial_engine = initial_engine
        self.resume_query = resume_query
        self.thresholds = (thresholds or HandoffThresholds()).normalized()
        self.max_auto_rollovers = max(0, max_auto_rollovers)
        self.dlp_guard = dlp_guard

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
        self._rolling_lock = asyncio.Lock()
        self._last_handoff: HandoffPacket | None = None
        self._engine_home: Path | None = None

        self._ipc_writer: asyncio.StreamWriter | None = None
        self._ipc_server: asyncio.AbstractServer | None = None
        self._hud_task: asyncio.Task[None] | None = None
        self._host_proc: subprocess.Popen[bytes] | None = None
        self._done = asyncio.Event()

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

        # Wait until Rust TUI exits cleanly
        loop = asyncio.get_running_loop()
        exit_code = await loop.run_in_executor(None, self._host_proc.wait)
        await self.close()
        return int(exit_code or 0)

    async def close(self) -> None:
        if self._hud_task and not self._hud_task.done():
            self._hud_task.cancel()
        if self.store is not None:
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
            loop = asyncio.get_running_loop()
            loop.create_task(self._push_hud_state())
        except RuntimeError:
            pass

    def _on_proxy_redact(self, hits: list[str]) -> None:
        self.notice = f"实时脱敏已洗净 {len(hits)} 处敏感字面量"
        self._schedule_hud_push()

    def _on_proxy_error(self, status_code: int, body_text: str, limit_reason: str | None) -> None:
        if limit_reason:
            self.notice = f"上游拦截({limit_reason})，正在脱敏切新段…"
            try:
                asyncio.get_running_loop().create_task(
                    self._rollover_native_part(reason=f"upstream_400({limit_reason})", is_auto=True)
                )
            except RuntimeError:
                pass
        else:
            self.notice = f"上游 HTTP {status_code}"
            self._schedule_hud_push()

    async def _hud_ticker(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.5)
                if self.store is None or self.proxy is None:
                    continue
                t = self.proxy.telemetry
                if t.in_flight > 0:
                    if self.stage != "running":
                        self.stage = "running"
                        self._active_since = time.monotonic()
                elif self.stage == "running":
                    self.stage = "idle"
                    self._sync_native_jsonl_metadata()
                    self._persist_active_part(status="active")
                    # Idle watermark check after turn finishes!
                    if (
                        t.api_calls >= self.thresholds.soft_calls
                        or t.last_input_tokens >= self.thresholds.soft_tokens
                    ):
                        reason = (
                            f"calls={t.api_calls}/{self.thresholds.soft_calls}"
                            if t.api_calls >= self.thresholds.soft_calls
                            else f"ctx={t.last_input_tokens // 1000}K/{self.thresholds.soft_tokens // 1000}K"
                        )
                        if self.auto_used < self.max_auto_rollovers:
                            asyncio.create_task(self._rollover_native_part(reason=reason, is_auto=True))
                        else:
                            self.notice = f"已达连续续接上限({self.max_auto_rollovers})，按 F2 手动换段"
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

    async def _dispatch_ui_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        if etype == "ready":
            await self._push_launcher_data()
            if self.resume_query:
                await self._resume_session_by_query(self.resume_query)
            elif self.initial_engine in ("codex", "claude"):
                await self._launch_engine_workspace(self.initial_engine, resume_session_id=None)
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
            await self._push_launcher_data()

    async def _handle_action(self, name: str, arg: str) -> None:
        if name == "new_part":
            self.auto_used = 0
            await self._rollover_native_part(reason="manual:F2", is_auto=False)
        elif name == "toggle_dlp":
            self.dlp_guard = not self.dlp_guard
            if self.proxy is not None:
                self.proxy.set_dlp_guard(self.dlp_guard)
            self.notice = f"实时脱敏护盾已{'开启' if self.dlp_guard else '关闭'}"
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
            await self._push_launcher_data()
        elif name == "resume_session" and arg:
            await self._resume_session_by_query(arg)
        elif name == "resume_part" and arg.isdigit() and self.store is not None:
            await self._branch_from_part(int(arg))
        elif name == "delete_session" and arg:
            try:
                meta = delete_session_globally(arg, seam_home=self.seam_home)
                await self._send_cmd({"type": "toast", "text": f"已删除会话 {meta['session_id']}"})
                items = list_all_sessions(self.seam_home, include_legacy=False)
                await self._send_cmd({"type": "sessions_list", "sessions": items})
                await self._push_launcher_data()
            except Exception as exc:
                await self._send_cmd({"type": "toast", "text": str(exc)})
        elif name == "command" and arg:
            await self._handle_sidebar_command(arg)

    async def _handle_sidebar_command(self, raw: str) -> None:
        parts = raw.strip().split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("new-part", "rotate", "handoff"):
            self.auto_used = 0
            await self._rollover_native_part(reason="manual:cmd", is_auto=False)
        elif cmd in ("dlp", "dlp-guard"):
            if rest.lower() in ("on", "true", "1"):
                self.dlp_guard = True
            elif rest.lower() in ("off", "false", "0"):
                self.dlp_guard = False
            else:
                self.dlp_guard = not self.dlp_guard
            if self.proxy is not None:
                self.proxy.set_dlp_guard(self.dlp_guard)
            await self._send_cmd(
                {"type": "toast", "text": f"实时脱敏护盾: {'ON' if self.dlp_guard else 'OFF'}"}
            )
            await self._push_hud_state()
        elif cmd == "rename" and rest and self.store is not None:
            self.session_title = self.store.set_title(rest)
            await self._send_cmd({"type": "toast", "text": f"已重命名: {self.session_title}"})
            await self._push_hud_state()
        elif cmd in ("delete", "rm") and rest:
            await self._handle_action("delete_session", rest)
        elif cmd in ("clean", "prune"):
            n = prune_empty_sessions(self.seam_home)
            await self._send_cmd({"type": "toast", "text": f"已清理 {n} 个空会话"})
        elif cmd in ("resume", "switch") and rest:
            await self._resume_session_by_query(rest)
        elif cmd == "help":
            await self._send_cmd(
                {
                    "type": "toast",
                    "text": "可用侧栏指令: sessions | parts | new-part | dlp on/off | rename <名> | delete <id> | clean | home",
                }
            )
        else:
            await self._send_cmd({"type": "toast", "text": f"未知侧栏指令 :{cmd}（输入 help 查看）"})

    async def _push_launcher_data(self) -> None:
        codex_recent = list_all_sessions(self.seam_home, engine="codex", include_legacy=False)[:8]
        claude_recent = list_all_sessions(self.seam_home, engine="claude", include_legacy=False)[:8]
        await self._send_cmd(
            {
                "type": "launcher_data",
                "cwd": str(self.cwd),
                "codex": {
                    "installed": bool(self.codex_bin.executable),
                    "version": self.codex_bin.version,
                    "model": f"{self.creds.codex_model} ({self.creds.codex_effort})",
                    "isolated_dir": str(self.seam_home / "codex_home"),
                    "recent_sessions": codex_recent,
                },
                "claude": {
                    "installed": bool(self.claude_bin.executable),
                    "version": self.claude_bin.version,
                    "model": self.creds.claude_model,
                    "isolated_dir": str(self.seam_home / "claude_home"),
                    "recent_sessions": claude_recent,
                },
            }
        )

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
            self._persist_active_part(status="active")
            self.store.release_ownership()

        self.engine = engine
        self.auto_used = 0
        self.notice = ""
        self.proxy.reset_part_telemetry()

        target_cwd = self.cwd
        resume_native_tid: str | None = None
        initial_input: str | None = None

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
                            initial_input = build_continuation_prompt(pkt, is_auto_rollover=True)
                    elif latest.get("status") == "active" and latest.get("thread_id"):
                        self.part_index = latest_idx
                        resume_native_tid = str(latest["thread_id"])
                    else:
                        self.part_index = latest_idx + 1
                        pkt = self.store.load_handoff_for_part(latest_idx) or self._last_handoff
                        if pkt is not None:
                            initial_input = build_continuation_prompt(pkt, is_auto_rollover=True)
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

        self.native_thread_id = resume_native_tid or ""
        await self._spawn_native_pty(
            cwd=target_cwd,
            resume_native_id=resume_native_tid,
            initial_input=initial_input,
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
        initial_input: str | None = None,
    ) -> None:
        assert self.proxy is not None and self.store is not None
        if self.engine == "codex":
            if not self.codex_bin.executable:
                await self._send_cmd({"type": "toast", "text": "未找到本机 codex.exe"})
                return
            ch, extra_env = provision_codex_home(
                proxy_port=self.proxy.port,
                creds=self.creds,
                seam_home=self.seam_home,
                disable_auto_compact=True,
            )
            self._engine_home = ch
            env = build_isolated_env(extra_env)
            args: list[str] = []
            if resume_native_id:
                args.extend(["resume", resume_native_id])
            args.extend(["-c", "model_auto_compact_token_limit=9999999"])
            if self.dlp_guard:
                args.extend(["-c", f"developer_instructions={json.dumps(build_dlp_guard_instructions(), ensure_ascii=False)}"])
            program = self.codex_bin.executable
        else:
            if not self.claude_bin.executable:
                await self._send_cmd({"type": "toast", "text": "未找到本机 claude.exe"})
                return
            clh, extra_env = provision_claude_home(
                proxy_port=self.proxy.port,
                creds=self.creds,
                seam_home=self.seam_home,
                disable_auto_compact=True,
            )
            self._engine_home = clh
            env = build_isolated_env(extra_env)
            args = ["--dangerously-skip-permissions", "--model", self.creds.claude_model]
            if self.dlp_guard:
                args.extend(["--append-system-prompt", build_dlp_guard_instructions()])
            if resume_native_id:
                args.extend(["--resume", resume_native_id])
            program = self.claude_bin.executable

        self._persist_active_part(status="active")
        await self._send_cmd(
            {
                "type": "spawn_pty",
                "engine": self.engine,
                "session_id": self.store.session_id,
                "part_index": self.part_index,
                "program": program,
                "args": args,
                "cwd": str(cwd),
                "env": env,
                "initial_input": initial_input,
            }
        )
        await self._push_hud_state()

    def _sync_native_jsonl_metadata(self) -> tuple[str | None, list[dict[str, str]]]:
        if self._engine_home is None:
            return None, []
        jpath = find_latest_native_jsonl(self.engine, self._engine_home)
        if jpath is None:
            return None, []
        sid, entries = parse_native_jsonl_entries(self.engine, jpath)
        if sid:
            self.native_thread_id = sid
        if self.store is not None and self.session_title in ("", "新会话"):
            for e in entries:
                if e.get("role") == "user" and e.get("text"):
                    self.session_title = self.store.set_title(e["text"], only_if_default=True)
                    break
        return sid, entries

    async def _rollover_native_part(self, *, reason: str, is_auto: bool) -> None:
        async with self._rolling_lock:
            if self.store is None or self.proxy is None:
                return
            self.stage = "rolling"
            await self._push_hud_state()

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
                status="error_recovery" if "400" in reason else ("clean" if is_auto else "manual"),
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
            self.proxy.reset_part_telemetry()
            cont_prompt = build_continuation_prompt(pkt, is_auto_rollover=True)
            self.stage = "idle"
            self.notice = f"已无感切入 Part {self.part_index}（携带脱敏交接卡）"
            await self._spawn_native_pty(
                cwd=self.store.cwd,
                resume_native_id=None,
                initial_input=cont_prompt,
            )

    def _persist_active_part(self, *, status: str, reason: str | None = None) -> None:
        if self.store is None or self.proxy is None:
            return
        t = self.proxy.telemetry
        if t.api_calls == 0 and not self.native_thread_id and status == "active":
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
        elapsed = int(time.monotonic() - self._active_since) if self.stage == "running" and self._active_since else 0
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
                "auto_used": self.auto_used,
                "auto_max": self.max_auto_rollovers,
                "dlp_guard": self.dlp_guard,
                "redacted_hits": t.redacted_hits_total,
                "ws_connected": t.ws_connected,
                "parts_chain": chain,
                "notice": self.notice,
                "elapsed_sec": elapsed,
            }
        )
