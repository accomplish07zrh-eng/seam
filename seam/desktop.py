"""Seam desktop broker. The window is a detachable client, never the PTY owner."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .config import discover_claude_binary, discover_codex_binary, discover_gemini_binary
from .isolation import (
    SEAM_SECRET_ENV, _file_lock, WindowsProcessJobGuard, atomic_write_text, build_isolated_env,
    load_credentials, secrets_path,
)
from .redact import redact_text
from .store import list_all_sessions
from .workspace_host import WorkspaceSupervisor

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parents[1]
HOST = ROOT / "host-node" / "desktop.mjs"
AI = ("codex", "claude", "gemini")
ACTIONS = {"configure", "new_part", "toggle_auto", "cycle_model", "cycle_effort", "set_goal"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def memory():
    """Read both physical and commit headroom, in MiB."""
    if sys.platform != "win32":
        return {}
    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (k, ctypes.c_uint64) for k in ("ram", "free", "limit", "available", "va", "free_va", "extra")
        ]
    s = Status()
    s.size = ctypes.sizeof(s)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return {}
    return {"ram": s.load, "free": s.free >> 20, "available": s.available >> 20,
            "commit": round(100 * (1 - s.available / max(1, s.limit)))}


def pressure(m):
    return bool(m and (m["free"] < 512 or m["available"] < 1024))


def shell_spec(engine, cwd):
    programs = {"cmd": ("cmd.exe", ["/D"]), "powershell": ("powershell.exe", ["-NoLogo"]),
                "wsl": ("wsl.exe", []), "shell": (os.environ.get("SHELL", "/bin/sh"), [])}
    if engine not in programs or (os.name == "nt" and engine == "shell"):
        raise ValueError("不支持的终端")
    name, args = programs[engine]
    if engine == "powershell" and shutil.which("pwsh.exe"):
        name = "pwsh.exe"
    program = shutil.which(name)
    if not program:
        raise ValueError(f"未找到 {name}")
    return dict(program=program, args=args, cwd=str(cwd), env=build_isolated_env({}), part_index=1)


def connection_url(value):
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("请检查接口地址和端口") from None
    if not host or port == 0 or parsed.username is not None or parsed.query or parsed.fragment or (
        "\\" in value or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        raise ValueError("请填写接口根地址，不含账号、密钥或查询参数")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("请使用 HTTPS 或本机 HTTP 地址")
    return value


def connections(home):
    creds = load_credentials(home)
    rows = []
    for engine in AI:
        url, key = creds.connection(engine)
        try:
            url = connection_url(url)
        except ValueError:
            url = ""
        if any(secret in url for secret in creds.all_secret_keys()):
            url = ""
        rows.append(dict(engine=engine, url=url, configured=bool(key)))
    return rows


def save_connection(home, msg):
    engine = msg["engine"]
    if engine not in AI:
        raise ValueError("未知引擎")
    prefix = "" if engine == "codex" else engine + "_"
    key = msg.get("key", "")
    if not isinstance(key, str) or not isinstance(msg.get("url", ""), str):
        raise ValueError("接口配置格式错误")
    key = key.strip()
    if key and (not key.isascii() or not key.isprintable() or " " in key):
        raise ValueError("请检查密钥，不能包含空格或换行")
    path = secrets_path(home)
    with _file_lock(home / "secrets.lock"):
        current = load_credentials(home)
        old_url, old_key = current.connection(engine)
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if msg.get("clear") is True:
            raw[prefix+"api_key"] = ""
        else:
            url = connection_url(msg["url"])
            if not key and (not old_key or old_url != url):
                raise ValueError("首次设置或更换接口地址时，请同时填写该引擎的密钥")
            if any(k and k in url for k in [key, *current.all_secret_keys()]):
                raise ValueError("请将密钥填入单独的密钥框")
            if engine == "codex" and not raw.get("gemini_upstream_url") and current.gemini_api_key:
                # Older installations inherited this URL. Pin it before editing Codex.
                raw["gemini_upstream_url"] = current.effective_gemini_upstream()
            raw[prefix+"upstream_url"] = url
            if key:
                raw[prefix+"api_key"] = key
        atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2))
        with contextlib.suppress(OSError):
            path.chmod(0o600)


def desktop_defaults(home):
    prefs = WorkspaceSupervisor.load_prefs(home)
    limit = max(-1, int(prefs.get("max_auto_rollovers", 5)))
    levels = WorkspaceSupervisor._thresholds_from_soft(
        int(prefs.get("soft_calls", 85)), int(prefs.get("soft_tokens", 215_000)))
    return dict(auto=bool(prefs.get("auto_enabled", True)) and limit != 0, limit=limit,
                softCalls=levels.soft_calls, softTokens=levels.soft_tokens)


def validate_settings(fields):
    if not isinstance(fields, dict):
        raise ValueError("无效的续接设置")
    for key, value in fields.items():
        if key in ("auto", "goalEnabled"):
            valid = isinstance(value, bool)
        elif key == "goal":
            valid = isinstance(value, str)
        elif key == "limit":
            valid = type(value) is int and value >= -1
        elif key == "softCalls":
            valid = type(value) is int and 25 <= value <= 92
        elif key == "softTokens":
            valid = type(value) is int and 100_000 <= value <= 235_000
        else:
            valid = False
        if not valid:
            raise ValueError("请检查续接设置中的数值")


class DesktopSupervisor(WorkspaceSupervisor):
    """Same isolated providers, telemetry and handoff as the CLI, without its TUI."""

    def settings(self):
        return dict(auto=self.auto_enabled, limit=self.max_auto_rollovers,
                    softCalls=self.thresholds.soft_calls, softTokens=self.thresholds.soft_tokens)

    def configure(self, fields):
        validate_settings(fields)
        limit = fields.get("limit", self.max_auto_rollovers)
        enabled = fields.get("auto", self.auto_enabled)
        if limit == 0:
            if fields.get("auto") and "limit" not in fields:
                limit = 5
            else:
                enabled = False
        self.max_auto_rollovers = limit
        self.auto_enabled = enabled
        self.thresholds = self._thresholds_from_soft(
            fields.get("softCalls", self.thresholds.soft_calls),
            fields.get("softTokens", self.thresholds.soft_tokens))
        self.goal_enabled = fields.get("goalEnabled", self.goal_enabled)
        self.pinned_goal = fields.get("goal", self.pinned_goal).strip()
        if not enabled:
            self._cooldown_resume_at = 0
        if self._pending_safe_stop and self._pending_safe_stop[1]:
            self._pending_safe_stop = None  # Re-evaluate after the next tick with the new limits.
        if self.notice.startswith(("已达连续", "冷却中(", "自动续接")):
            self.notice = ""

    def _restore_session_settings(self, st):
        super()._restore_session_settings(st)
        self.auto_used = int(st.get("desktop_auto_used", 0))
        self.configure(st.get("desktop_settings", {}))

    def _persist_session_settings(self):
        super()._persist_session_settings(desktop_settings=self.settings(), desktop_auto_used=self.auto_used)

    async def start(self, task, send, resume):
        self._host_missing = True
        self.manual = 0
        self.entered = False
        self.task = task
        self.send = send
        self.guard_two_turns = False  # Never use a synthetic receipt as the second user turn.
        if not resume:
            fields = task.pop("settings", {})
            self.configure(fields)
            self.initial_goal_enabled = self.goal_enabled
            self.initial_pinned_goal = self.pinned_goal
        await self._start_proxy()
        await self._launch_engine_workspace(self.engine, resume_session_id=resume)
        if self.store is None or not task.get("sid") or self._host_missing:
            raise ValueError(self.notice or "启动失败")
        if resume:
            self.manual = int(self.store.load_state().get("desktop_manual", {}).get(str(self.part_index), 0))
        if task["label"] and not resume:
            self.session_title = self.store.set_title(task["label"])
        if not resume and not self.store._materialized:
            self.store.update_metadata(title=self.session_title)
        self._persist_session_settings()
        await self._push_hud_state()
        self._hud_task = asyncio.create_task(self._hud_ticker())

    def _sync_native_jsonl_metadata(self):
        # Parallel tasks can have the same cwd. Never guess a Codex id from mtime.
        if self.engine == "codex" and not self.native_thread_id and not (
            self.proxy and self.proxy.telemetry.observed_thread_id
        ):
            return None, []
        return super()._sync_native_jsonl_metadata()

    def _on_user_turn(self):
        if not self.entered:
            return
        self.manual += 1
        self.entered = False
        super()._on_user_turn()
        if self.store:
            counts = self.store.load_state().get("desktop_manual", {})
            counts[str(self.part_index)] = self.manual
            self.store.update_metadata(desktop_manual=counts)

    def _pending_requirement(self):
        s = self._last_jsonl_summary
        if self.manual < 2:
            return "需要两次手动提交"
        if not s or s.assistant_replies + s.tool_calls < 16:
            return "助手回复和工具调用合计未满 16"
        return ""

    def _auto_ready(self):
        t = self.proxy.telemetry
        if t.api_calls < self.thresholds.soft_calls and t.last_input_tokens < self.thresholds.soft_tokens:
            return True
        return not self._pending_requirement()

    def _on_proxy_error(self, status_code, body_text, limit_reason):
        if limit_reason and (not self.auto_enabled or not self._has_auto_budget() or self._pending_requirement()):
            self.notice = "上游已停止本段，请检查进度和交接条件"
            self._schedule_hud_push()
            return
        super()._on_proxy_error(status_code, body_text, limit_reason)

    async def _send_cmd(self, payload):
        kind = payload["type"]
        if kind == "toast":
            self.notice = payload["text"]
            if self.task.get("sid") and not self._host_missing:
                self.task.update(state="failed", notice=self.notice)
        elif kind in ("spawn_pty", "send_pty_input", "submit_pty_prompt"):
            if kind == "spawn_pty":
                self._host_missing = False
                if payload.get("seamless_swap"):
                    self.manual = 0
                    self.entered = False
                self.task["sid"] = payload["session_id"]
                self.task["state"] = "starting"
            if kind == "submit_pty_prompt":
                self._sync_native_jsonl_metadata()
                self.entered = False
            await self.send(self.task["id"], **payload)

    async def _push_hud_state(self):
        if not self.proxy or not self.store or self.task["state"] == "failed":
            return
        t, s = self.proxy.telemetry, self._last_jsonl_summary
        stage = self.stage
        if self._second_turn_sent or self._closing_interrupt_in_progress:
            stage = "rolling"
        elif self._cooldown_resume_at:
            stage = "cooldown"
        elif t.last_status_code >= 400:
            stage = "error"
        exhausted = self.auto_enabled and not self._has_auto_budget()
        awaiting = self.auto_enabled and not exhausted and not self._auto_ready() and stage != "rolling"
        if awaiting and stage == "idle":
            stage = "waiting"
        if self.task["state"] not in ("starting", "failed", "queued"):
            self.task["state"] = stage
        notice = self.notice
        if not self.creds.connection(self.engine)[1]:
            notice = "尚未配置此引擎的密钥，请打开 API 设置，保存后重新打开任务。"
        elif exhausted and stage == "idle":
            notice = "已达连续续接上限，可调高上限或手动提交新指令。"
        elif awaiting:
            notice = "自动交接等待中 · " + self._pending_requirement() + "。接近上限，请检查任务。"
        self.task.update(title=self.session_title, model=self.session_model, effort=self.session_effort,
                         **self.settings(), used=self.auto_used, part=self.part_index, calls=t.api_calls,
                         tokens=t.last_input_tokens, notice=notice, goal=self.pinned_goal, goalEnabled=self.goal_enabled,
                         manual=self.manual, users=self.part_user_turns, automatic=self._part_auto_user_turns,
                         replies=s.assistant_replies if s else 0, tools=s.tool_calls if s else 0,
                         files=s.touched_files if s else [])


class Broker:
    def __init__(self, home):
        self.home = Path(home)
        self.key = secrets.token_urlsafe(32)
        self.tasks = {}
        self.supervisors = {}
        self.clients = {}
        self.watchers = {}
        self.previews = {}
        self.node = None
        self.guard = WindowsProcessJobGuard()
        self.binaries = None
        self.queue = asyncio.Queue()
        self.last_active = time.monotonic()
        self.done = asyncio.Event()
        self.jobs = []

    async def start(self):
        node = str(ROOT / "node.exe") if FROZEN else shutil.which("node")
        if not node or not (HOST.parent / "node_modules/@xterm/addon-serialize").is_dir():
            raise RuntimeError("需要 Node.js 和终端依赖，请在 host-node 中执行 bun install")
        self.node = await asyncio.create_subprocess_exec(
            node, str(HOST), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=16 << 20, creationflags=NO_WINDOW, env=clean_env())
        self.guard.assign_pid(self.node.pid)
        self.jobs = [asyncio.create_task(f()) for f in (self.read_host, self.publish, self.worker)]

    async def send(self, task_id, **payload):
        if task_id not in self.tasks and payload["type"] not in ("stop", "watch"):
            return
        if payload["type"] == "spawn_pty":
            payload["env"] = clean_env(payload["env"])
            payload["attached"] = any(task_id in active for active in self.clients.values())
            payload.update(self.tasks[task_id].get("size", {}))
        self.node.stdin.write((json.dumps(dict(payload, id=task_id), ensure_ascii=False) + "\n").encode())
        await self.node.stdin.drain()

    async def read_host(self):
        try:
            async for line in self.node.stdout:
                msg = json.loads(line)
                tid, kind = msg["id"], msg["type"]
                task = self.tasks.get(tid)
                if not task:
                    continue
                if kind == "exit":
                    if msg.get("code"):
                        task.update(state="failed", notice=f"终端已退出，退出码 {msg['code']}")
                        sup = self.supervisors.pop(tid, None)
                        if sup:
                            await sup.close()
                    else:
                        await self.stop(tid)
                elif kind == "error":
                    task.update(state="failed", notice=msg["message"])
                elif kind == "started":
                    task.update(state="idle", part=msg["part"], pid=msg["pid"])
                elif kind in ("snapshot", "data", "preview"):
                    audience = self.clients
                    if kind == "preview":
                        audience = self.watchers
                        if not any(tid in ids for ids in audience.values()):
                            continue
                        sup = self.supervisors.get(tid)
                        if sup:
                            for key in sup.creds.all_secret_keys():
                                msg["text"] = msg["text"].replace(key, "[REDACTED]")
                        msg["text"] = redact_text(msg["text"])
                        self.previews[tid] = msg
                        line = json.dumps(msg, ensure_ascii=False).encode()
                    for ws, active in list(audience.items()):
                        if tid in active and not ws.closed:
                            try:
                                await asyncio.wait_for(ws.send_str(line.decode()), 2)
                            except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                                asyncio.create_task(ws.close())
        finally:
            self.done.set()

    async def publish(self):
        prev = {}
        while True:
            m = memory()
            rows = list(self.tasks.values())
            raw = json.dumps(dict(type="tasks", tasks=rows, memory=m), ensure_ascii=False)
            if rows or self.clients:
                self.last_active = time.monotonic()
            elif time.monotonic() - self.last_active > 90:
                self.done.set()
            for ws in list(self.clients):
                if not ws.closed and raw != prev.get(ws):
                    try:
                        await asyncio.wait_for(ws.send_str(raw), 2)
                        prev[ws] = raw
                    except (asyncio.TimeoutError, RuntimeError, ConnectionError):
                        await ws.close()
            prev = {w: r for w, r in prev.items() if w in self.clients}
            await asyncio.sleep(.35)

    async def worker(self):
        while True:
            tid = await self.queue.get()
            try:
                task = self.tasks.get(tid)
                if not task:
                    continue
                if pressure(memory()):
                    task.update(state="queued", notice="可用内存偏低，等待释放后启动")
                    self.queue.put_nowait(tid)
                    await asyncio.sleep(1)
                    continue
                task.update(state="starting", notice="")
                engine, cwd = task["engine"], Path(task["cwd"])
                if engine in AI:
                    if self.binaries is None:
                        self.binaries = tuple(await asyncio.gather(
                            asyncio.to_thread(discover_codex_binary), asyncio.to_thread(discover_claude_binary),
                            asyncio.to_thread(discover_gemini_binary, self.home)))
                    if tid not in self.tasks:
                        continue
                    if task.get("sid"):
                        row = self.history().get(task["sid"])
                        if not row or row["active_elsewhere"] or not Path(row["cwd"]).is_dir():
                            raise ValueError("原会话已被占用，或原目录已不存在")
                    sup = DesktopSupervisor(cwd=cwd, seam_home=self.home, initial_engine=engine,
                                            binaries=self.binaries, initial_pinned_goal=task["goal"])
                    self.supervisors[tid] = sup
                    await sup.start(task, self.send, task.get("sid"))
                    if tid not in self.tasks:
                        await sup.close()
                else:
                    await self.send(tid, type="spawn_pty", **shell_spec(engine, cwd))
                await asyncio.sleep(.12)
            except Exception as e:
                sup = self.supervisors.pop(tid, None)
                if sup:
                    await sup.close()
                if tid in self.tasks:
                    self.tasks[tid].update(state="failed", notice=str(e)[:220])
            finally:
                self.queue.task_done()

    async def stop(self, tid):
        if self.tasks.pop(tid, None) is None:
            return
        self.previews.pop(tid, None)
        for ids in self.watchers.values():
            ids.discard(tid)
        if self.node.returncode is None:
            await self.send(tid, type="stop")
        sup = self.supervisors.pop(tid, None)
        if sup:
            await sup.close()

    async def close(self):
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        for tid in list(self.tasks):
            with contextlib.suppress(ConnectionError):
                await self.stop(tid)
        if self.node:
            self.node.stdin.close()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.node.wait(), 3)
        self.guard.close()

    def history(self):
        return {r["session_id"]: r for r in list_all_sessions(self.home)}

    def add(self, msg):
        sid = msg.get("sid")
        if sid:
            row = self.history().get(sid)
            if not row or row["active_elsewhere"] or any(t.get("sid") == sid for t in self.tasks.values()):
                raise ValueError("该会话已打开或不存在")
            engine, cwd = row["engine"], Path(row["cwd"])
            if row["latest_status"] == "active" and (
                not row["latest_thread_id"] or row["latest_thread_id"].startswith("pending_")
            ):
                raise ValueError("未记录原生会话 ID，无法精确恢复")
        else:
            engine = msg["engine"]
            cwd = Path(msg["cwd"]).expanduser()
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("工作目录不存在，请输入完整路径")
        if engine not in (*AI, "cmd", "powershell", "wsl", "shell"):
            raise ValueError("未知引擎")
        settings = msg.get("settings", {}) if not sid and engine in AI else {}
        validate_settings(settings)
        tid = secrets.token_hex(10)
        self.tasks[tid] = dict(id=tid, engine=engine, cwd=str(cwd.resolve()), sid=sid,
                               title=msg.get("title") or (row["title"] if sid else cwd.name or engine),
                               label=msg.get("title", ""), state="queued", part=1, goal=msg.get("goal", ""), settings=settings)
        self.queue.put_nowait(tid)
        return tid

    async def watch(self, ws, ids):
        # Preview access never grants input/resize access. Share one screen reader across windows.
        before = self.watchers.pop(ws, set())
        active = {tid for tid in ids if tid in self.tasks}
        if active:
            self.watchers[ws] = active
        if active == before:
            return
        union = set().union(*self.watchers.values())
        for tid in self.previews.keys() - union:
            del self.previews[tid]
        if self.node.returncode is None:
            await self.send("", type="watch", ids=sorted(union))
        for tid in active - before:
            if tid in self.previews and not ws.closed:
                await ws.send_json(self.previews[tid])

    async def subscribe(self, ws, ids):
        old = self.clients[ws]
        self.clients[ws] = {i for i in ids if i in self.tasks}
        for tid in old - self.clients[ws]:
            if not any(tid in others for others in self.clients.values()):
                await self.send(tid, type="detach")
        for tid in self.clients[ws]:
            await self.send(tid, type="attach")

    async def dispatch(self, ws, msg):
        op = msg["type"]
        if op in ("connections", "save_connection"):
            if op == "save_connection":
                await asyncio.to_thread(save_connection, self.home, msg)
            await ws.send_json(dict(type="connections", rows=connections(self.home),
                                    saved=msg["engine"] if op == "save_connection" else ""))
            return
        if op == "new":
            count = int(msg.get("count", 1))
            if count < 1 or (msg.get("sid") and count != 1):
                raise ValueError("恢复任务需要单独选择一个会话")
            if count == 1:
                tid = self.add(msg)
                await ws.send_json(dict(type="created", id=tid))
            else:
                base = msg.get("title") or Path(msg["cwd"]).name or msg["engine"]
                for i in range(count):
                    if ws.closed:
                        break
                    self.add(dict(msg, title=f"{base} · {i+1:02d}"))
                    if i % 32 == 31:
                        await asyncio.sleep(.05)
                await ws.send_json(dict(type="created", batch=True))
            return
        if op == "watch":
            await self.watch(ws, msg["ids"])
            return
        if op == "view":
            await self.subscribe(ws, msg["ids"])
            return
        if op == "history":
            keys = ("session_id", "title", "engine", "cwd", "latest_part_index", "updated_at", "active_elsewhere")
            rows = [{k: row[k] for k in keys} for row in self.history().values()]
            await ws.send_json(dict(type="history", rows=rows))
            return
        tid = msg.get("id")
        if tid not in self.tasks:
            return
        task, sup = self.tasks[tid], self.supervisors.get(tid)
        if op == "stop":
            await self.stop(tid)
        elif op == "input" and tid in self.clients[ws] and task["state"] not in ("starting", "queued", "failed"):
            if sup:
                if msg["text"] in ("\r", "\n", "\r\n"):
                    sup._sync_native_jsonl_metadata()
                    sup.entered = True
                await sup._dispatch_ui_event({"type": "user_typing"})
            await self.send(tid, type="send_pty_input", text=msg["text"])
        elif op == "resize" and tid in self.clients[ws]:
            task["size"] = dict(cols=max(10, min(600, int(msg["cols"]))),
                                rows=max(3, min(300, int(msg["rows"]))))
            await self.send(tid, type="resize", **task["size"])
        elif op == "action" and sup and msg["name"] in ACTIONS:
            if task["state"] in ("starting", "queued", "failed"):
                raise ValueError("请等待当前终端就绪")
            if msg["name"] == "new_part" and not sup.proxy.telemetry.api_calls:
                raise ValueError("当前还没有可交接的请求")
            if msg["name"] in ("configure", "toggle_auto"):
                if sup._second_turn_sent or sup._rolling_lock.locked() or sup._closing_interrupt_in_progress:
                    raise ValueError("正在交接，请在本次交接完成后修改设置")
                sup.configure(msg["arg"] if msg["name"] == "configure" else {"auto": not sup.auto_enabled})
                sup._persist_session_settings()
            elif msg["name"] != "new_part" or not (sup._second_turn_sent or sup._rolling_lock.locked()
                                                    or sup._closing_interrupt_in_progress or sup._pending_safe_stop):
                await sup._handle_action(msg["name"], msg.get("arg", ""))
            await sup._push_hud_state()
        elif op == "read" and sup and sup.store:
            part = int(msg["part"])
            name = "transcripts" if msg.get("transcript") else "handoffs"
            file = sup.store.root / name / f"part-{part:03d}.md"
            body = file.read_text(encoding="utf-8") if file.is_file() else "此段暂无记录"
            await ws.send_json(dict(type="record", id=tid, text=body))
        elif op == "git":
            await ws.send_json(dict(type="record", id=tid, text=await asyncio.to_thread(git_diff, task["cwd"])))

    async def connect(self, request):
        if request.headers.get("Origin") and request.headers["Origin"] != "null":
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(request)
        try:
            hello = await ws.receive_json(timeout=5)
            if not isinstance(hello, dict) or not secrets.compare_digest(hello.get("key", ""), self.key):
                await ws.close(code=1008)
                return ws
            await ws.send_json(dict(type="defaults", settings=desktop_defaults(self.home)))
            self.clients[ws] = set()
            async for frame in ws:
                if frame.type == web.WSMsgType.TEXT:
                    try:
                        await self.dispatch(ws, json.loads(frame.data))
                    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                        await ws.send_json(dict(type="error", message=str(exc)[:220]))
        except (asyncio.TimeoutError, ValueError, TypeError, ConnectionError):
            pass
        finally:
            if ws in self.clients:
                await self.watch(ws, [])
                await self.subscribe(ws, [])
                del self.clients[ws]
        return ws


def clean_env(env=None):
    return {k: v for k, v in (env or os.environ).items()
            if k.upper() not in SEAM_SECRET_ENV}


def git_diff(cwd):
    result = subprocess.run(["git", "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv",
                             "--stat", "--patch", "HEAD", "--"], cwd=cwd, capture_output=True,
                            timeout=10, creationflags=NO_WINDOW)
    raw = result.stdout or result.stderr
    return redact_text(raw[:100000].decode("utf-8", "replace")) + (
        "\n… 仅显示前 100 KB" if len(raw) > 100000 else "") or "没有已跟踪的文件变更"


async def serve(home):
    broker = Broker(home)
    app = web.Application()
    app.router.add_get("/desktop", broker.connect)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    state = home / "desktop.json"
    try:
        await broker.start()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        info = dict(pid=os.getpid(), port=runner.addresses[0][1], key=broker.key)
        atomic_write_text(state, json.dumps(info))
        state.chmod(0o600)
        await broker.done.wait()
    finally:
        if state.exists() and json.loads(state.read_text())["pid"] == os.getpid():
            state.unlink()
        await runner.cleanup()
        await broker.close()


def endpoint(home):
    from .store import _is_pid_alive
    try:
        info = json.loads((home / "desktop.json").read_text())
        if _is_pid_alive(info["pid"]):
            return info
    except (OSError, ValueError, KeyError):
        pass
    return None


def launch(home, cwd, args):
    import argparse
    parser = argparse.ArgumentParser(prog="seam desktop")
    parser.add_argument("--cwd", type=Path, default=cwd)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--dev", action="store_true")
    options = parser.parse_args(args)
    info = endpoint(home)
    if options.status:
        print(f"Seam Desktop PID {info['pid']}" if info else "Seam Desktop 未运行")
        return 0
    exe = ROOT / "desktop/dist/Seam/Seam.exe"
    if not exe.is_file() or options.dev:
        nsh = shutil.which("nsh")
        if not nsh:
            parser.error("找不到桌面应用，请先运行 nsh package desktop --target windows -o desktop/dist")
        cmd = [nsh, "run", str(ROOT / "desktop")]
    else:
        cmd = [str(exe)]
    with _file_lock(home / "desktop-start.lock", timeout=10):
        info = endpoint(home) or start_broker(home)
    if not info:
        parser.error(f"后台启动失败，请查看 {home / 'desktop.log'}")
    env = dict(clean_env(), SEAM_DESKTOP_PORT=str(info["port"]), SEAM_DESKTOP_KEY=info["key"],
               SEAM_DESKTOP_CWD=str(options.cwd.resolve()))
    if cmd[0] == str(exe):
        subprocess.Popen(cmd, env=env, cwd=exe.parent)
        return 0
    return subprocess.call(cmd, env=env, cwd=ROOT)


def start_broker(home):
    home.mkdir(exist_ok=True, parents=True)
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    with (home / "desktop.log").open("ab") as log:
        args = ["--broker"] if FROZEN else ["-m", "seam.desktop"]
        proc = subprocess.Popen([sys.executable, *args, str(home)], cwd=ROOT,
                                env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags,
                                start_new_session=os.name != "nt")
    for _ in range(100):
        time.sleep(.08)
        info = endpoint(home)
        if info or proc.poll() is not None:
            break
    return info


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
