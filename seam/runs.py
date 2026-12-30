"""Named dispatch and grouped reads for shared desktop tasks."""

import asyncio
import hashlib
import json
import re

from .redact import redact_text
from .vault import reveal, seal
from .wake import problem
from .workflow import TURN_POLICY

BULK = (
    "submit",
    "steer",
    "withdraw",
    "configure",
    "note",
    "retry",
    "retry_swap",
    "check_lane",
    "cancel_lane",
    "recheck",
    "interrupt",
    "new_part",
)


def name(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[\w][\w.-]{0,47}", value)
        or re.fullmatch(r"[a-f0-9]{16}|[a-f0-9]{20}", value)
        or redact_text(value) != value
    ):
        raise ValueError(
            "分工名称须为 1–48 位字母、数字、点、下划线或短横线，不能使用任务编号或密钥"
        )
    return value


def prepare(msg):
    """Resolve named dependencies once, before the desktop validates the entire plan."""
    run = name(msg.pop("id"))
    if msg.get("sid") or "prompts" in msg or "batch" in msg:
        raise ValueError("派工请使用 prompt 或 jobs，恢复旧会话请使用 new")
    msg.update(type="new")
    msg.setdefault("title", run)
    msg.setdefault("engine", "codex")
    if "prompt" in msg:
        if "jobs" in msg:
            raise ValueError("请使用 prompt 或 jobs 之一")
        msg["jobs"] = [dict(prompt=msg.pop("prompt"))]
    if "jobs" not in msg:
        msg["jobs"] = [{} for _ in range(msg.get("count", 1))]
    jobs = list(msg["jobs"]) if isinstance(msg["jobs"], list) else msg["jobs"]
    msg["jobs"] = jobs
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("需要至少一个任务")
    names = {}
    for i, job in enumerate(jobs, 1):
        if not isinstance(job, dict) or set(job) - {
            "name",
            "engine",
            "prompt",
            "needs",
        }:
            raise ValueError("每路支持 name、engine、prompt 和 needs")
        label = name(job.get("name", str(i)))
        if label in names:
            raise ValueError("分工名称重复")
        deps = job.get("needs", [])
        if not isinstance(deps, list) or (deps and msg.get("serial")):
            raise ValueError("needs 应为数组，不能与 serial 同时使用")
        for dep in deps:
            if isinstance(dep, str) and dep not in names:
                raise ValueError("只能依赖已声明的分工 · " + dep)
        jobs[i - 1] = dict(
            job, name=label, needs=[names[d] if isinstance(d, str) else d for d in deps]
        )
        names[label] = i
    msg.setdefault("count", len(jobs))
    msg.setdefault("reviewLimit", 3)
    msg.setdefault("finish", True)
    digest = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).hexdigest()
    return dict(name=run, labels=list(names), digest=digest)


def review_key(ids):
    return ",".join(sorted(ids))


class Runs:
    def __init__(self, control):
        self.c = control
        self.b = control.b
        self.registry = self.b.studio.options.setdefault("runs", {})
        self.reviews = self.b.studio.options.setdefault("reviews", {})
        self.answers = self.b.studio.options.setdefault("answers", {})
        self.lock = asyncio.Lock()

    def register(self, spec, ids):
        self.registry[spec["name"]] = dict(
            digest=spec["digest"],
            lanes=dict(zip(spec["labels"], ids)),
            batch=self.b.tasks[ids[0]]["plan"].get("batch"),
        )

    async def launch(self, msg, source, actor, reply):
        check = msg.pop("check", False)
        notify = msg.pop("notify", False)
        if type(check) != bool or type(notify) != bool:
            raise ValueError("check 和 notify 必须是布尔值")
        spec = prepare(msg)
        if msg.get("after"):
            if not isinstance(msg["after"], list):
                raise ValueError("after 需要前置任务名列表")
            msg["after"] = list(
                dict.fromkeys(i for r in msg["after"] for i in self.resolve(r))
            )
        ref = spec["name"]
        async with self.lock:
            existing = self.registry.get(ref)
            if existing and spec["digest"] != existing["digest"]:
                raise ValueError("此名称已用于另一份分工，请换名或用 status 查看原任务")
            if check:
                preview = await self.b.dispatch(reply, msg, run=spec, preview=True)
                if any(lane["turnReview"] for lane in preview["lanes"]):
                    preview["turnPolicy"] = TURN_POLICY
                return preview
            if not existing:
                await self.c.dispatch(reply, msg, source, actor, run=spec)
            record = self.registry[ref]
            ids = list(record["lanes"].values())
            batch = record["batch"]
            out = dict(
                run=ref,
                ids=ids,
                batchId=batch,
                lanes=record["lanes"],
                reused=bool(existing),
                cursor=self.c.activity.cursor,
                resultCommand="seam control result " + ref,
            )
            if any((self.b.tasks.get(i) or self.b.studio.results.get(i, {})).get("plan", {}).get("turnReview") for i in ids):
                out["turnPolicy"] = TURN_POLICY
            if notify:
                try:
                    row = next(
                        (
                            w
                            for w in reversed(self.c.watches.rows.values())
                            if w["actor"] == actor and w["state"] == "waiting"
                            and w.get("batch") == batch
                            and set(w["ids"]) == set(ids)
                        ),
                        None,
                    )
                    if not row:
                        row = self.c.watches.create(
                            actor, None if batch else ids[0], batch, source
                        )
                    out.update(
                        watch=row["watch"],
                        command="seam control wait --watch " + row["watch"],
                    )
                except ValueError as exc:
                    out["notificationError"] = str(exc)
            return out

    def resolve(self, target):
        if not target:
            return []
        root, sep, label = target.partition("/")
        record = self.registry.get(root)
        if not record:
            return [target]
        if not sep:
            return list(record["lanes"].values())
        if label not in record["lanes"]:
            raise ValueError("未知分工 · " + target)
        return [record["lanes"][label]]

    def target(self, msg):
        tid = msg.get("id")
        if tid:
            ids = self.resolve(tid)
            if len(ids) > 1:
                if msg["type"] not in ("batch", "events", "watch", "list"):
                    raise ValueError(
                        "请选择具体分工，例如 名称/分工，或用 apply 批量操作"
                    )
                msg["batch"] = self.registry[tid]["batch"]
                msg.pop("id")
            else:
                msg["id"] = ids[0]
        if msg.get("batch") in self.registry:
            batch = self.registry[msg["batch"]]["batch"]
            if not batch:
                raise ValueError("此名称对应单路任务，请按名称操作")
            msg["batch"] = batch

    def select(self, msg):
        if sum(k in msg for k in ("id", "targets", "batch")) != 1:
            raise ValueError("需要指定任务名、targets 或 batch 之一")
        if "batch" in msg:
            batch = msg["batch"]
            if not batch:
                raise ValueError("批次不能为空")
            if batch in self.registry:
                return self.resolve(batch)
            rows = {**self.b.studio.results, **self.b.tasks}
            ids = [
                i for i, t in rows.items() if t.get("plan", {}).get("batch") == batch
            ]
            if not ids:
                raise ValueError("找不到批次")
            return ids
        refs = msg.get("targets", [msg.get("id")])
        if (
            not isinstance(refs, list)
            or not refs
            or not all(isinstance(r, str) and r for r in refs)
        ):
            raise ValueError("请指定有效的任务名称")
        return list(dict.fromkeys(i for ref in refs for i in self.resolve(ref)))

    def capture(self, task):
        """Keep a protected, bounded delivery after the native terminal closes."""
        tid = task["id"]
        sup = self.b.supervisors.get(tid)
        summary = getattr(sup, "_last_jsonl_summary", None)
        if not task.get("plan", {}).get("ref") and not any(
            tid in row["ids"] for row in self.c.watches.rows.values()
        ):
            return
        answer = summary.last_assistant_text if summary else ""
        files = list(task.get("files") or [])[:50]
        try:
            data = self.c.clean(
                tid,
                dict(
                    answer=answer[-12000:], files=files, truncated=len(answer) > 12000
                ),
            )
            self.answers[tid] = seal(json.dumps(data, ensure_ascii=False))
        except (ValueError, OSError):
            self.b.studio.warning = "无法保存交付摘要"

    def mark_review_started(self, ids):
        self.reviews[review_key(ids)] = dict(
            ids=ids, passed=False, log="联合验收中断，尚无结果"
        )
        self.b.studio.save()

    def record_review(self, report):
        info = {
            k: report[k]
            for k in ("ids", "passed", "branch", "head", "cwd")
            if k in report
        }
        info["log"] = seal(redact_text(report.get("log", ""))[-3000:])
        self.reviews[review_key(report["ids"])] = info
        self.b.studio.save()

    def review(self, ids):
        live = self.b.integration or {}
        if set(live.get("ids", [])) == set(ids):
            return live
        return self.reviews.get(review_key(ids), {})

    def report(self, msg):
        ids = self.select(msg)
        detail = msg["type"] == "result"
        rows = []
        done = 0
        known = {**self.b.studio.results, **self.b.tasks}
        fallback = {
            t["id"]: t for t in self.b.studio.sessions.values() if t["id"] in ids
        }
        for tid in ids:
            t = known.get(tid)
            if not t:
                if tid not in fallback and not any(
                    tid in r["lanes"].values() for r in self.registry.values()
                ):
                    raise ValueError("找不到任务 · " + tid)
                t = dict(fallback.get(tid, {}), state="disconnected")
            plan = t.get("plan", {})
            row = {
                k: t[k]
                for k in (
                    "title",
                    "engine",
                    "part",
                    "revision",
                    "calls",
                    "turnProgress",
                    "turnReviewPending",
                    "replies",
                    "tools",
                    "users",
                    "manual",
                    "automatic",
                    "agentTurns",
                    "tokens",
                    "inFlight",
                    "http",
                    "streamError",
                    "consecutiveErrors",
                    "limitReached",
                    "lastActor",
                    "checkState",
                    "verifiedHead",
                    "checkNote",
                    "budgetKey",
                    "pendingInstruction",
                    "instructionError",
                    "branch",
                    "lastFailure",
                )
                if t.get(k) is not None
            }
            row.update(
                id=tid,
                ref=plan.get("ref", tid),
                state=t.get("state", t.get("status")),
                live=tid in self.b.tasks,
            )
            if (
                self.b.delivered(t)
                and not t.get("instructionError")
                and not t.get("pendingInstruction")
            ):
                done += 1
            else:
                issue = problem(t, self.b.prefs)
                if row["state"] == "disconnected":
                    row.update(issue="disconnected", inspect="recovery")
                elif issue:
                    row.update(
                        issue=issue[0],
                        inspect="screen"
                        if issue[0] in ("permission", "loop")
                        else "result" if issue[0] == "turn_review" else "trail",
                    )
                if t.get("notice"):
                    row["notice"] = t["notice"][:240]
                if row["live"] and plan.get("after"):
                    row["blockedBy"] = [
                        known.get(i, {}).get("plan", {}).get("ref", i)
                        for i in self.b.dependencies(t)
                    ]
                if t.get("_typing"):
                    row["draftPending"] = True
            if detail:
                row.update(
                    {
                        k: t[k]
                        for k in (
                            "cwd",
                            "sid",
                            "checkSeconds",
                            "cost",
                            "lifetimeInput",
                            "lifetimeOutput",
                            "metric",
                        )
                        if k in t
                    }
                )
                row["files"] = list(t.get("files") or [])[:50]
                sup = self.b.supervisors.get(tid)
                summary = getattr(sup, "_last_jsonl_summary", None)
                answer = summary.last_assistant_text if summary else ""
                clipped = False
                if not row["live"] and tid in self.answers:
                    try:
                        saved = json.loads(reveal(self.answers[tid]))
                        answer = saved["answer"]
                        row["files"] = saved["files"]
                        clipped = saved["truncated"]
                    except (OSError, ValueError, KeyError, TypeError):
                        row["answerUnavailable"] = True
                if answer:
                    limit = 12000 if len(ids) == 1 else max(240, 20000 // len(ids))
                    row.update(
                        answer=answer[-limit:], truncated=clipped or len(answer) > limit
                    )
            rows.append(self.c.clean(tid, row))
        pending = self.c.watches.review_pending(ids)
        report = {} if pending else self.review(ids)
        state = "working"
        if any(r.get("issue") for r in rows):
            state = "attention"
        elif done == len(ids):
            state = (
                "checking"
                if pending
                else "attention"
                if report and not report.get("passed")
                else "completed"
            )
        out = dict(
            state=state,
            done=done,
            total=len(rows),
            tasks=rows,
            cursor=self.c.activity.cursor,
        )
        if any(row.get("turnReviewPending") for row in rows):
            out["turnPolicy"] = TURN_POLICY
        if report:
            info = {
                k: report[k] for k in ("passed", "head", "branch", "cwd") if k in report
            }
            if detail:
                info["log"] = reveal(report.get("log", ""))[-3000:]
            out["integration"] = self.c.clean("", info)
        return out

    async def apply(self, msg, source, actor):
        ids = self.select(msg)
        action = msg.get("action")
        if "check" in msg and type(msg["check"]) is not bool:
            raise ValueError("check 必须是布尔值")
        if action not in BULK:
            raise ValueError("批量操作支持 " + ", ".join(BULK))
        if action == "configure":
            from .desktop import validate_settings

            validate_settings(msg["settings"])
        if action in ("submit", "steer", "note") and not msg.get("text", "").strip():
            raise ValueError("请输入指令或留言")
        selected = []
        for tid in ids:
            t = self.b.tasks.get(tid)
            if not t:
                raise ValueError("任务未打开 · " + tid)
            if action in ("submit", "steer") and tid not in self.b.supervisors:
                raise ValueError("批量指令仅支持已启动的 AI 终端")
            selected.append(
                dict(
                    id=tid,
                    ref=t["plan"].get("ref", tid),
                    revision=t.get("revision", 0),
                    part=t["part"],
                )
            )
        if msg.get("check"):
            return dict(action=action, targets=selected)
        guards = msg.get("guards")
        if guards is not None and (not isinstance(guards, list) or guards != selected):
            raise ValueError("预览后任务已变化，请重新预览")

        async def one(target):
            payload = {k: msg[k] for k in ("text", "settings", "ttl") if k in msg}
            payload.update(
                {k: target[k] for k in ("id", "part", "revision")}, type=action
            )
            try:
                result = await self.c.execute(source, actor, payload)
                return dict(
                    ref=target["ref"],
                    ok=True,
                    **{k: v for k, v in result.items() if k != "ok"},
                )
            except (KeyError, ValueError, OSError, RuntimeError, TimeoutError) as exc:
                return dict(
                    ref=target["ref"],
                    id=target["id"],
                    ok=False,
                    error=redact_text(str(exc))[:240],
                )

        results = await asyncio.gather(*(one(t) for t in selected))
        return dict(ok=all(r["ok"] for r in results), results=results)
