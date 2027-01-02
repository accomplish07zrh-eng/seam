"""Shared desktop operations. The desktop broker alone owns the processes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections import deque
from pathlib import Path

from aiohttp import web

from . import __version__, workflow
from .isolation import atomic_write_text
from .redact import redact_text
from .vault import reveal, seal
from .wake import Watches
from .runs import Runs, BULK

LABELS = {
    "new": "创建任务",
    "steer": "排入补充指令",
    "accept_short": "确认短任务，保留实际轮次",
    "withdraw": "撤回补充指令",
    "submit": "下发指令",
    "input": "提交终端输入",
    "image": "粘贴图片",
    "interrupt": "发送中断",
    "stop": "结束任务",
    "retry": "重试启动",
    "retry_swap": "重试交接",
    "release": "解除依赖",
    "recheck": "核对依赖",
    "check_lane": "发起验收",
    "cancel_lane": "取消验收",
    "extend_budget": "追加预算",
    "batch": "调整批次",
    "policy": "修改值守设置",
    "relay": "传入草稿",
    "restore": "恢复工作区",
    "archive": "归档会话",
    "integrate": "联合验收",
    "cancel_review": "取消联合验收",
    "save_connection": "修改连接",
    "push_verified": "推送已验收分支",
    "action": "修改任务",
    "trash_sessions": "移入回收站",
    "restore_sessions": "还原会话",
    "open": "打开工作区",
    "note": "留言",
    "experience": "更新项目经验",
    "notebook": "修改模板",
}
RETRY_QUIET = 20
READ = {
    "list",
    "status",
    "result",
    "runs",
    "get",
    "events",
    "screen",
    "trail",
    "history",
    "recovery",
    "acceptance",
    "candidate",
    "connections",
    "probe",
    "models",
    "report",
    "read",
    "git",
    "inspect_skill",
    "capabilities",
    "site",
}
OPS = (
    {"watch", "wait", "inbox", "unwatch"}
    | READ
    | set(LABELS)
    | {"configure", "new_part", "dispatch", "apply"}
) - {"input", "image", "relay"}
TASK_OPS = {
    "accept_short",
    "steer",
    "withdraw",
    "submit",
    "interrupt",
    "stop",
    "action",
    "retry",
    "retry_swap",
    "release",
    "recheck",
    "check_lane",
    "cancel_lane",
    "extend_budget",
    "read",
    "git",
    "screen",
    "get",
}
SETTINGS = {
    "auto": "自动续接",
    "limit": "续接上限",
    "goal": "任务目标",
    "goalEnabled": "任务模式",
    "softCalls": "请求阈值",
    "softTokens": "上下文阈值",
}


class Activity:
    """Monotonic local cursor. Persist summaries, never raw shell input or credentials."""

    def __init__(self, home):
        self.path = home / "activity.json"
        self.rows = deque(maxlen=512)
        self.wakeup = asyncio.Event()
        self.states = {}
        self.dirty = False
        self.failed = self.readonly = False
        if self.path.exists():
            try:
                rows = json.loads(
                    reveal(json.loads(self.path.read_text(encoding="utf8")))
                )
                if not isinstance(rows, list) or any(
                    not isinstance(r, dict)
                    or not isinstance(r.get("seq"), int)
                    or not {"id", "batch", "actor", "op", "text", "at", "source"}
                    <= r.keys()
                    for r in rows
                ):
                    raise ValueError
                self.rows.extend(rows)
            except (OSError, ValueError, TypeError):
                self.failed = self.readonly = True
        self.cursor = self.rows[-1]["seq"] if self.rows else 0

    def emit(self, source, actor, op, text, task=None):
        self.cursor = max(self.cursor + 1, time.time_ns() // 1000000)
        task = task or {}
        self.rows.append(
            dict(
                seq=self.cursor,
                at=int(time.time()),
                source=source,
                actor=actor,
                op=op,
                text=text[:280],
                id=task.get("id", ""),
                part=task.get("part"),
                batch=task.get("plan", {}).get("batch", ""),
            )
        )
        self.dirty = True
        self.wakeup.set()
        self.wakeup = asyncio.Event()

    def flush(self):
        if self.readonly or not self.dirty:
            return
        self.dirty = False
        try:
            atomic_write_text(
                self.path,
                json.dumps(seal(json.dumps(list(self.rows), ensure_ascii=False))),
            )
            self.failed = False
        except (OSError, ValueError):
            self.failed = True

    def observe(self, tasks):
        for tid in self.states.keys() - tasks.keys():
            self.states.pop(tid)
        for tid, t in tasks.items():
            status = (
                t.get("state"),
                t.get("part"),
                t.get("checkState"),
                bool(t.get("permission")),
                bool(t.get("loop")),
                bool(t.get("stalled")),
                t.get("budgetKey"),
            )
            if self.states.get(tid) == status:
                continue
            self.states[tid] = status
            state, part, check, permission, loop, stalled, budget = status
            label = (
                "需要授权"
                if permission
                else "疑似循环"
                if loop
                else "可能停滞"
                if stalled
                else "预算用尽"
                if budget
                else {
                    "queued": "排队",
                    "starting": "正在启动",
                    "idle": "已就绪",
                    "waiting": "等待处理",
                    "running": "工作中",
                    "retrying": "重试中",
                    "cooldown": "等待重试",
                    "rolling": "正在交接",
                    "failed": "启动失败",
                    "error": "请求异常",
                    "completed": "已完成",
                    "checking": "验收中",
                }.get(state, state)
            )
            self.emit(
                "system",
                "Seam",
                "state",
                str(label) + (" · " + check if check else ""),
                t,
            )

    async def read(self, after=0, tid=None, wait=0, limit=100, batch=None):
        if not 0 <= wait <= 60 or not 1 <= limit <= 512 or after < 0:
            raise ValueError("等待范围 0–60 秒，条数 1–512，游标不能为负")
        deadline = time.monotonic() + wait
        while True:
            gap = bool(
                after
                and (after > self.cursor or self.rows and after < self.rows[0]["seq"])
            )
            rows = [
                r
                for r in self.rows
                if (not tid or r["id"] == tid)
                and (not batch or r["batch"] == batch)
                and (gap or r["seq"] > after)
            ]
            left = deadline - time.monotonic()
            if rows or gap or left <= 0:
                more = len(rows) > limit
                return dict(
                    events=rows[:limit],
                    cursor=rows[limit - 1]["seq"] if more else self.cursor,
                    more=more,
                    gap=gap,
                    persisted=not self.failed,
                )
            try:
                await asyncio.wait_for(self.wakeup.wait(), left)
            except asyncio.TimeoutError:
                pass


class Reply:
    closed = False
    result = None

    async def send_json(self, value):
        self.result = value


class Control:
    def __init__(self, broker):
        self.b = broker
        self.activity = Activity(broker.home)
        self.watches = Watches(broker)
        self.runs = Runs(self)
        self.requests = {}
        self.receipts = {}
        self.deliveries = set()
        self.locks = {}

    def describe(self, task, detail=False):
        fields = (
            "id engine title cwd state sid part pid model effort revision creator lastActor calls tokens "
            "childCalls childInput childOutput cachedTokens cacheRate manual automatic agentTurns users tools replies inFlight notice "
            "permission loop stalled attention checkState checkNote budgetKey budgetSummary branch http "
            "limitReached streamError consecutiveErrors turnProgress turnReviewPending "
            "verifiedHead reviewOf reviewId auto limit softCalls softTokens caps goalEnabled label pendingInstruction instructionError"
        )
        data = {k: task[k] for k in fields.split() if k in task}
        data["revision"] = task.get("revision", 0)
        data["draftPending"] = bool(task.get("_typing"))
        plan = task.get("plan", {})
        data.update(
            batch=plan.get("batch"),
            after=plan.get("after", []),
            ref=plan.get("ref", task["id"]),
        )
        if detail:
            data["goal"] = task.get("goal", "")
            data["plan"] = workflow.public_plan(plan)
            sup = self.b.supervisors.get(task["id"])
            summary = getattr(sup, "_last_jsonl_summary", None)
            if summary:
                data["lastAnswer"] = summary.last_assistant_text[-12000:]
        return self.clean(task["id"], data)

    def clean(self, tid, value):
        if isinstance(value, str):
            return self.b.sanitize(tid, value)
        if isinstance(value, list):
            return [self.clean(tid, v) for v in value]
        if isinstance(value, dict):
            return {k: self.clean(tid, v) for k, v in value.items()}
        return value

    async def screen(self, task, lines):
        if not task.get("pid") or not 1 <= lines <= 200:
            raise ValueError("终端未就绪或行数不在 1–200 范围内")
        token = secrets.token_hex(12)
        tid = task["id"]
        future = self.receipts[token] = asyncio.get_running_loop().create_future()
        try:
            await self.b.send(tid, type="screen", token=token, lines=lines)
            text = await asyncio.wait_for(future, 10)
            return dict(id=tid, text=self.b.sanitize(tid, text)[-40000:])
        finally:
            self.receipts.pop(token, None)

    async def write_terminal(self, task, text, sup=None):
        token = secrets.token_hex(12)
        future = self.receipts[token] = asyncio.get_running_loop().create_future()
        try:
            if sup:
                await sup._send_cmd(
                    dict(
                        type="submit_pty_prompt", text=text, multiline=True, token=token
                    )
                )
            else:
                await self.b.send(
                    task["id"], type="send_pty_input", text=text, token=token
                )
            if not await asyncio.wait_for(future, 10):
                task["_typing"] = True
                raise ValueError("终端已切换或暂不可写，请检查草稿")
        except (TimeoutError, ConnectionError) as exc:
            task["_typing"] = True
            raise ValueError("未收到终端回执，请先核对画面，勿重复提交") from exc
        finally:
            self.receipts.pop(token, None)

    @staticmethod
    def prompt(text):
        text = text.strip().replace("\r\n", "\n")
        if (
            not text
            or len(text) > 32000
            or any(ord(c) < 32 and c != "\n" for c in text)
        ):
            raise ValueError("请输入 1–32000 字的纯文本指令")
        return text

    @staticmethod
    def reviewable(t):
        """Delivered, terminal still open: review comments belong in the same session."""
        return t["state"] == "completed" and bool(t.get("pid")) and not t.get("plan", {}).get("strict")

    @staticmethod
    def resumable(t, sup):
        """The CLI gave up on a transient upstream failure and is back at its prompt."""
        if not sup or t["state"] != "error" or t.get("monitorError"):
            return False
        tel = sup.proxy.telemetry
        return bool(
            (tel.stream_error or tel.last_status_code in (408, 429, 500, 502, 503, 504, 529))
            and not tel.last_limit_reason
            and not tel.in_flight
        )

    def steer(self, t, msg, source, actor):
        """An unsent prompt belongs to this live PTY only. Never replay on reattach."""
        sup = self.b.supervisors.get(t["id"])
        ttl = msg.get("ttl", 900)
        if type(ttl) != int or not 1 <= ttl <= 86400:
            raise ValueError("补充指令有效期为 1–86400 秒")
        if (
            not sup
            or not t.get("pid")
            or t.get("reviewOf")
            or t.get("swapping")
            or t.get("pendingInstruction")
        ):
            raise ValueError("需要已启动且没有待发指令的 AI 终端")
        if (
            t.get("_typing")
            or t.get("permission")
            or t.get("loop")
            or t.get("budgetKey")
            or (
                t["state"] not in ("idle", "waiting", "running", "retrying")
                and not self.reviewable(t)
                and not self.resumable(t, sup)
            )
            or t.get("checkState") in ("checking", "requested", "repair")
        ):
            raise ValueError("终端有草稿或需先处理当前状态")
        text = self.prompt(msg["text"])
        t["_steer"] = dict(
            text=text,
            part=t["part"],
            pid=t["pid"],
            source=source,
            deadline=time.monotonic() + ttl,
        )
        t["pendingInstruction"] = dict(
            actor=actor, expires=int(time.time()) + ttl, chars=len(text)
        )

    def drop(self, t, reason=None):
        t.pop("_steer", None)
        pending = t.pop("pendingInstruction", None)
        if pending and reason:
            t["instructionError"] = reason
            self.activity.emit(
                "system", "Seam", "undelivered", pending["actor"] + " · " + reason, t
            )

    def delivery_ready(self, t):
        job = t.get("_steer")
        lock = self.locks.get(t["id"])
        if not job or (lock and lock.locked()):
            return False
        sup = self.b.supervisors.get(t["id"])
        if time.monotonic() >= job["deadline"]:
            self.drop(t, "补充指令超时，未发送")
        elif (
            not sup
            or job["part"] != t["part"]
            or job["pid"] != t.get("pid")
            or t.get("swapping")
            or t.get("_typing")
            or t["state"] in ("rolling", "failed", "checking")
            or (t["state"] == "completed" and not self.reviewable(t))
            or t.get("checkState") in ("checking", "requested", "repair")
        ):
            self.drop(t, "终端已变化，补充指令未发送")
        elif (t["state"] in ("idle", "waiting") or self.reviewable(t) or self.resumable(t, sup)) and not (
            sup.entered
            or t.get("inFlight")
            or t.get("permission")
            or t.get("loop")
            or t.get("budgetKey")
            or time.monotonic() < t.get("_submittedUntil", 0)
        ):
            tel = sup.proxy.telemetry
            failed = self.resumable(t, sup)
            return not (
                tel.in_flight
                # The failed follow-up will never answer that tool call. Wait past the CLI's own retries.
                or (tel.last_response_has_tool_call and not failed)
                or (failed and time.time() < max(tel.retry_after, tel.last_activity_ts + RETRY_QUIET))
                or sup._second_turn_sent
                or sup._rolling_lock.locked()
                or sup._pending_safe_stop
                or sup._closing_interrupt_in_progress
                or time.time() - tel.last_activity_ts < 1
            )
        return False

    async def deliver(self, t):
        if not self.delivery_ready(t):
            return
        job = t["_steer"]
        actor = t["pendingInstruction"]["actor"]
        try:
            await self.dispatch(
                Reply(),
                dict(type="submit", id=t["id"], part=job["part"], text=job["text"]),
                job["source"],
                actor,
                queued=job,
            )
        except (OSError, ValueError, RuntimeError, TimeoutError):
            self.drop(t, "补充指令未能确认送达，请核对终端")

    def pump(self):
        for t in self.b.tasks.values():
            if self.delivery_ready(t):
                job = asyncio.create_task(self.deliver(t))
                self.deliveries.add(job)
                job.add_done_callback(self.deliveries.discard)

    async def submit(self, task, msg):
        tid = task["id"]
        sup = self.b.supervisors.get(tid)
        if task.get("reviewOf") or not task.get("pid") or task.get("swapping"):
            raise ValueError("当前终端无法接收指令")
        if msg["type"] == "interrupt":
            await self.b.prepare_input(task, "\x03")
            await self.write_terminal(task, "\x03")
            task.pop("_typing", None)
            return
        text = self.prompt(msg["text"])
        if (
            time.monotonic() < task.get("_submittedUntil", 0)
            or task.get("_typing")
            or (sup and sup.entered)
            or task.get("permission")
            or task.get("loop")
            or task.get("inFlight")
            or (
                (task["state"] not in ("idle", "waiting") and not self.reviewable(task) and not self.resumable(task, sup))
                or task.get("budgetKey")
                or task.get("checkState") in ("requested", "repair")
            )
        ):
            raise ValueError("终端忙、有未提交的输入或需要处理，请核对后重试")
        if sup and (
            sup._second_turn_sent
            or sup._rolling_lock.locked()
            or sup._closing_interrupt_in_progress
            or sup._pending_safe_stop
            or sup.proxy.telemetry.in_flight
        ):
            raise ValueError("正在交接或有未完成的请求")
        if not sup and "\n" in text:
            raise ValueError("普通 Shell 每次只提交一行")
        await self.b.prepare_input(task, text)
        if sup:
            await self.write_terminal(task, text, sup)
            # Do not accept a stale completion marker before this new turn reaches the native log.
            sup._checked_turn = (sup.part_index, sup.part_user_turns)
            sup._part_confirmed_complete = False
            task["turnReviewPending"] = False
            task["agentTurns"] = task.get("agentTurns", 0) + 1
            task["_submittedUntil"] = time.monotonic() + 2
        else:
            await self.write_terminal(task, text + "\r")

    async def dispatch(
        self, ws, msg, source="desktop", actor="桌面", *, run=None, queued=None
    ):
        op = msg["type"]
        if op in ("watch_wakeup", "remove_wakeup"):
            if op == "watch_wakeup":
                self.watches.create(actor, msg.get("id"), msg.get("batch"))
            else:
                self.watches.remove(msg["watch"])
            await ws.send_json(
                dict(type="wakeups", rows=list(self.watches.rows.values()))
            )
            return
        if op == "activity":
            recent = list(self.activity.rows)[-100:][::-1]
            ids = {r["id"] for r in recent}
            for watch in self.watches.rows.values():
                ids.update(watch["ids"])
            titles = {
                tid: self.b.sanitize(tid, str(self.b.studio.results[tid]["title"]))[
                    :100
                ]
                for tid in ids
                if tid in self.b.studio.results and tid not in self.b.tasks
            }
            await ws.send_json(
                dict(
                    type="activity",
                    rows=recent,
                    titles=titles,
                    cursor=self.activity.cursor,
                    persisted=not self.activity.failed,
                    watches=list(self.watches.rows.values()),
                )
            )
            return
        if (
            op not in LABELS
            or (
                op == "experience" and msg.get("action") not in ("save", "clearLessons")
            )
            or (op == "notebook" and not (msg.get("name") and "data" in msg))
        ):
            return await self.b.dispatch(ws, msg)
        tid = msg.get("id", "")
        task = self.b.tasks.get(tid)
        if op in TASK_OPS and not task:
            raise ValueError("找不到任务，请刷新任务列表")
        lock = self.locks.setdefault(tid, asyncio.Lock())
        async with lock:
            if task and self.b.tasks.get(tid) is not task:
                raise ValueError("任务已经关闭")
            if (
                task
                and "revision" in msg
                and task.get("revision", 0) != msg["revision"]
            ):
                raise ValueError("任务已被更新，请刷新后再提交")
            if (
                op != "read"
                and task
                and "part" in msg
                and task.get("part") != msg["part"]
            ):
                raise ValueError("终端已换段，请刷新后再提交")
            if op == "action" and (
                tid not in self.b.supervisors
                or msg["name"]
                not in (
                    "configure",
                    "new_part",
                    "toggle_auto",
                    "cycle_model",
                    "cycle_effort",
                    "set_goal",
                )
            ):
                raise ValueError("任务未就绪或操作无效")
            if op == "retry" and (
                task["state"] != "failed"
                or not task.get("retry")
                or tid in self.b.supervisors
            ):
                raise ValueError("本路当前不可重试")
            if op == "retry_swap" and not (
                task["state"] == "failed"
                and task.get("retrySwap")
                and tid in self.b.supervisors
            ):
                raise ValueError("当前没有失败的交接")
            if op in ("release", "recheck") and task["state"] != "queued":
                raise ValueError("当前任务未在排队")
            if op == "accept_short":
                sup = self.b.supervisors.get(tid)
                if (not sup or not task.get("pid") or not task.get("turnReviewPending")
                        or type(msg.get("revision")) is not int or type(msg.get("part")) is not int):
                    raise ValueError("请刷新本段短任务状态，提供当前 revision 和 part")
                await sup.accept_short()
            elif op == "steer":
                self.steer(task, msg, source, actor)
                task["turnReviewPending"] = False
                task.pop("instructionError", None)
            elif op == "withdraw":
                if not task.get("pendingInstruction") and not task.get(
                    "instructionError"
                ):
                    raise ValueError("当前没有待发指令")
                self.drop(task)
                task.pop("instructionError", None)
            elif op == "submit" or op == "interrupt":
                if op == "submit" and task.get("_steer") is not queued:
                    raise ValueError("有待发指令，请先核对或撤回")
                await self.submit(task, msg)
                self.drop(task)
                task.pop("instructionError", None)
            elif op == "note":
                if not msg.get("text", "").strip() or (tid and not task):
                    raise ValueError("请检查留言和任务编号")
            elif op == "open":
                from .desktop import launch

                await asyncio.to_thread(
                    launch, self.b.home, Path(msg.get("cwd") or Path.cwd()), []
                )
            else:
                result = (
                    await self.b.dispatch(ws, msg, run=run)
                    if run
                    else await self.b.dispatch(ws, msg)
                )
                if op in ("new", "restore"):
                    if source != "desktop" and op == "new" and result:
                        ws.result.update(
                            ids=result,
                            batchId=self.b.tasks[result[0]]["plan"].get("batch"),
                        )
                        if any(self.b.tasks[i]["plan"].get("turnReview") for i in result):
                            ws.result["turnPolicy"] = workflow.TURN_POLICY
                    for i in result or []:
                        item = self.b.tasks.get(i)
                        if item:
                            item.setdefault("creator", actor)
                            if source != "desktop" and item.get("firstPrompt"):
                                item["agentTurns"] = 1
                            self.changed(
                                item,
                                source,
                                actor,
                                op,
                                LABELS[op] + " · " + item["engine"],
                            )
                            if i in self.b.studio.queue:
                                self.b.studio.enqueue(item, save=False)
                    if result:
                        self.b.studio.save()
                    return
            label = LABELS[op]
            if (
                task
                and op in ("input", "image", "relay")
                and (op != "input" or tid in self.b.clients.get(ws, ()))
            ):
                self.drop(task, "收到桌面输入，补充指令已撤销")
            if op == "input":
                if not task or tid not in self.b.clients.get(ws, ()):
                    return
                text = msg["text"]
                if text in ("\x03", "\x15"):
                    task.pop("_typing", None)
                    if text != "\x03":
                        return
                    label = "发送中断"
                elif text not in ("\r", "\n", "\r\n"):
                    if text and (
                        not text.startswith("\x1b[")
                        or text.startswith(("\x1b[200~", "\x1b[A", "\x1b[B"))
                    ):
                        task["_typing"] = True
                    return
                else:
                    task.pop("_typing", None)
            if op in ("relay", "image") and task:
                task["_typing"] = True
            if op == "action":
                label = {
                    "new_part": "请求换段",
                    "cycle_model": "切换模型",
                    "cycle_effort": "切换推理强度",
                    "toggle_auto": "切换自动续接",
                    "set_goal": "修改目标",
                    "configure": "修改续接设置",
                }[msg["name"]]
                if msg["name"] == "configure":
                    label += " · " + "，".join(
                        SETTINGS[k] + (" " + str(v) if k != "goal" else "")
                        for k, v in msg["arg"].items()
                    )
            if op == "note":
                label = "留言 · " + self.b.sanitize(tid, msg["text"].strip())
            if op == "submit":
                label += f" · {len(msg['text'])} 字"
            if op == "stop" and msg.get("completed"):
                label = "提交完成"
            if op == "batch":
                label += " · " + str(msg["action"])
            self.changed(task, source, actor, op, label, msg.get("batch"))

    def changed(self, task, source, actor, op, label, batch=None):
        if task:
            task.update(revision=task.get("revision", 0) + 1, lastActor=actor)
        self.activity.emit(
            source, actor, op, label, task or {"plan": {"batch": batch or ""}}
        )

    async def execute(self, source, actor, data):
        msg = dict(data)
        op = msg["type"]
        if op not in OPS:
            raise ValueError("不支持该操作，请查看 capabilities")
        if (
            "check" in msg
            and op not in ("dispatch", "apply")
            or "notify" in msg
            and op != "dispatch"
        ):
            raise ValueError("check 仅用于 dispatch 或 apply，notify 仅用于 dispatch")
        if op == "dispatch":
            return await self.runs.launch(msg, source, actor, Reply())
        if op == "runs":
            return dict(
                runs=[
                    dict(name=k, batch=r["batch"], lanes=r["lanes"])
                    for k, r in self.runs.registry.items()
                ]
            )
        if op in ("status", "result"):
            return self.runs.report(msg)
        if op == "apply":
            return await self.runs.apply(msg, source, actor)
        if msg.get("id") and msg.get("batch") and op != "events":
            raise ValueError("请指定名称或批次之一")
        self.runs.target(msg)
        tid = msg.get("id", "")
        task = self.b.tasks.get(tid)
        if op in TASK_OPS and not task:
            raise ValueError("找不到任务，请刷新任务列表")
        if op == "watch":
            row = self.watches.create(actor, tid, msg.get("batch"), source)
            return dict(row, command="seam control wait --watch " + row["watch"])
        if op == "wait":
            return await self.watches.wait(msg["watch"], msg.get("wait", 30))
        if op == "inbox":
            return dict(
                watches=[
                    r
                    for r in self.watches.rows.values()
                    if not msg.get("mine") or r["actor"] == actor
                ]
            )
        if op == "unwatch":
            return self.watches.remove(msg["watch"], actor, source)
        if op == "capabilities":
            from .desktop import desktop_defaults

            return dict(
                version=__version__,
                operations=sorted(OPS),
                bulk=list(BULK),
                settings=desktop_defaults(self.b.home),
                turnPolicy=workflow.TURN_POLICY,
            )
        if op == "site":
            return await self.b.read_site(str(msg.get("path") or ""), str(msg.get("click") or ""))
        if op == "list":
            return dict(
                tasks=[
                    self.describe(t)
                    for t in self.b.tasks.values()
                    if (not tid or t["id"] == tid)
                    and (not msg.get("batch") or t["plan"].get("batch") == msg["batch"])
                ],
                cursor=self.activity.cursor,
            )
        if op == "get":
            return self.describe(task, True)
        if op == "events":
            return await self.activity.read(
                msg.get("after", 0),
                tid,
                msg.get("wait", 0),
                msg.get("limit", 100),
                msg.get("batch"),
            )
        if op == "screen":
            return await self.screen(task, msg.get("lines", 40))
        if op == "new":
            msg.setdefault("engine", "codex")
            if "prompt" in msg:
                if "jobs" in msg or "prompts" in msg:
                    raise ValueError("请使用 prompt 或 jobs 之一")
                msg["jobs"] = [dict(prompt=msg["prompt"])]
            if "jobs" in msg:
                msg.setdefault("count", len(msg["jobs"]))
                msg.setdefault("reviewLimit", 3)
                msg.setdefault("finish", True)
                msg.setdefault("turnReview", True)
        if op in ("configure", "new_part"):
            msg.update(type="action", name=op, arg=msg.get("settings", {}))
        if op == "read" and tid not in self.b.supervisors:
            raise ValueError("此终端没有会话记录")
        if op == "inspect_skill":
            msg["token"] = "control"
        if op == "batch" and msg.get("action") not in ("pause", "resume", "retry"):
            raise ValueError("批次操作支持 pause、resume、retry")
        if op == "save_connection" and (
            msg.get("key") or msg.get("clear") or msg.get("url")
        ):
            raise ValueError("请在本机连接设置中更换地址或密钥")
        if op in ("models", "probe") and (msg.get("url") or msg.get("key")):
            raise ValueError("请选择已保存的连接")
        sink = Reply()
        if op in ("models", "probe"):
            await self.b.provider_check(sink, msg)
        else:
            await self.dispatch(sink, msg, source, actor)
        value = sink.result or {"ok": True}
        if task:
            value.update(id=tid, revision=task.get("revision", 0))
            if op == "steer":
                value.update(state="queued", pending=task["pendingInstruction"])
        return self.clean(tid, value)

    async def handle(self, request):
        if "Origin" in request.headers or not secrets.compare_digest(
            request.headers.get("Authorization", "").encode(),
            ("Bearer " + self.b.key).encode(),
        ):
            raise web.HTTPForbidden()
        self.b.last_active = time.monotonic()
        try:
            data = await request.json()
            source = data.pop("source")
            actor = data.pop("actor")
            if (
                source not in ("cli", "mcp", "acp")
                or not re.fullmatch(r"[\w .@-]{1,40}", actor)
                or not actor.strip()
            ):
                raise ValueError("请提供简短的操作者名称")
            actor = source.upper() + " · " + redact_text(actor.strip())
            key = data.pop("requestId", None)
            if (
                key
                and not data.get("check")
                and data["type"] not in READ | {"wait", "inbox"}
            ):
                fingerprint = hashlib.sha256(
                    json.dumps(data, sort_keys=True).encode()
                ).digest()
                identity = (actor, str(key))
                if identity in self.requests:
                    previous, result = self.requests[identity]
                    if previous != fingerprint:
                        raise ValueError("相同 requestId 对应了不同操作")
                    if result is None:
                        raise ValueError(
                            "该操作正在进行，请稍后使用相同 requestId 查询"
                        )
                    return web.json_response(result)
                self.requests[identity] = (fingerprint, None)
                try:
                    result = await self.execute(source, actor, data)
                except BaseException:
                    self.requests.pop(identity, None)
                    raise
                self.requests[identity] = (fingerprint, result)
                if len(self.requests) > 512:
                    self.requests.pop(next(iter(self.requests)))
            else:
                result = await self.execute(source, actor, data)
            return web.json_response(result)
        except (
            ValueError,
            KeyError,
            OSError,
            TypeError,
            AttributeError,
            IndexError,
            OverflowError,
            TimeoutError,
        ) as exc:
            message = (
                str(exc)
                if isinstance(exc, ValueError)
                else "操作失败，请核对参数或终端状态"
            )
            return web.json_response(dict(error=redact_text(message)[:240]), status=400)
