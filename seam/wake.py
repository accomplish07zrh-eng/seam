"""One-shot notifications. No model calls, injected input, background shell or callbacks."""

import asyncio
import secrets
import time


def problem(t, prefs):
    """Return reason and required continuous duration, or nothing for normal work."""
    state = t.get("state", t.get("status"))
    if t.get("instructionError"):
        return "undelivered", 0
    if state == "closed":
        return "closed", 0
    if state == "failed":
        if (
            t.get("retry")
            and prefs["night"]
            and t.get("attempts", 0) < prefs["retries"]
            and not t.get("permission")
        ):
            return None
        return "failed", 0
    if state == "completed":
        return (
            ("blocked", 2)
            if t.get("plan", {}).get("strict") and not t.get("verifiedHead")
            else None
        )
    if t.get("permission"):
        return "permission", 8
    if t.get("inheritError") or t.get("checkState") == "blocked":
        return "blocked", 2
    if state in ("rolling", "cooldown", "starting", "checking") or t.get(
        "checkState"
    ) in ("requested", "checking"):
        return None
    if t.get("budgetStop") or (
        t.get("budgetKey")
        and not t.get("inFlight")
        and state in ("queued", "waiting", "idle")
    ):
        return "budget", 3
    if t.get("loop"):
        return "loop", 15
    if state == "error":
        return "error", 5 if t.get("limitReached") or t.get("http") in (400, 401, 403) else 60
    if state == "waiting" and t.get("turnReviewPending"):
        if t.get("pendingInstruction") or t.get("_typing") or t.get("inFlight"):
            return None
        return "turn_review", 3
    if state == "retrying" and t.get("consecutiveErrors", 0) >= 3:
        return "error", 60
    if t.get("stalled") and t.get("attention"):
        return "stalled", 30
    if (
        t.get("attention")
        and t.get("checkState") != "repair"
        and (state != "running" or t.get("_noProgress"))
    ):
        return "attention", 45
    return None


class Watches:
    def __init__(self, broker):
        self.b = broker
        self.rows = broker.studio.options.setdefault("wakeups", {})
        self.signals = {}
        self.since = {}

    def save(self):
        self.b.studio.save()
        if self.b.studio.readonly or self.b.studio.warning:
            raise ValueError("无法保存通知，请检查工作区")

    def create(self, actor, tid=None, batch=None, source="desktop"):
        if bool(tid) == bool(batch):
            raise ValueError("请选择一个任务或一个批次")
        all_rows = {**self.b.studio.results, **self.b.tasks}
        ids = [
            i
            for i, t in all_rows.items()
            if (i == tid if tid else t.get("plan", {}).get("batch") == batch)
        ]
        if not ids:
            raise ValueError("未找到该任务或批次")
        for row in self.rows.values():
            if (
                row["actor"] == actor
                and row["batch"] == batch
                and set(row["ids"]) == set(ids)
                and row["state"] == "waiting"
            ):
                return row
        key = secrets.token_hex(10)
        row = dict(
            watch=key,
            actor=actor,
            ids=ids,
            batch=batch,
            state="waiting",
            created=int(time.time()),
            resultCommand="seam control result "
            + ("--batch " + batch if batch else tid),
        )
        if self.review_pending(ids):
            row["reviewExpected"] = True
        ref = all_rows[ids[0]].get("plan", {}).get("ref")
        if ref:
            row["resultCommand"] = "seam control result " + (
                ref.split("/")[0] if batch else ref
            )
        self.rows[key] = row
        try:
            self.save()
        except ValueError:
            del self.rows[key]
            raise
        self.b.control.activity.emit(
            source,
            actor,
            "watch",
            "已关注 " + str(len(ids)) + " 路",
            {"id": tid or "", "plan": {"batch": batch}},
        )
        self.tick()
        return row

    def review_pending(self, ids):
        return (self.b.verifying and set(ids) == set(self.b.review_ids)) or any(
            set(ids) == set(job["ids"]) for job in self.b.studio.plans.values()
        )

    def remove(self, key, actor="桌面", source="desktop"):
        if key not in self.rows:
            raise ValueError("找不到该通知")
        row = self.rows.pop(key)
        try:
            self.save()
        except ValueError:
            self.rows[key] = row
            raise
        self.b.control.activity.emit(
            source,
            actor,
            "unwatch",
            "已移除静默通知 · " + row["actor"],
            {
                "id": row["ids"][0] if len(row["ids"]) == 1 else "",
                "plan": {"batch": row["batch"]},
            },
        )
        if key in self.signals:
            self.signals.pop(key).set()
        return dict(watch=key, state="removed")

    async def wait(self, key, seconds):
        if not 0 <= seconds <= 60:
            raise ValueError("单次等待范围为 0–60 秒")
        row = self.rows.get(key)
        if not row:
            raise ValueError("找不到该通知")
        if row["state"] == "waiting" and seconds:
            try:
                await asyncio.wait_for(
                    self.signals.setdefault(key, asyncio.Event()).wait(), seconds
                )
            except asyncio.TimeoutError:
                pass
        return self.rows.get(key, dict(watch=key, state="removed"))

    def tick(self):
        now = time.monotonic()
        seen = set()
        dirty = False
        for key, row in self.rows.items():
            if row["state"] != "waiting":
                continue
            done = 0
            issues = []
            for tid in row["ids"]:
                t = self.b.tasks.get(tid) or self.b.studio.results.get(tid)
                if (
                    t
                    and self.b.delivered(t)
                    and not t.get("instructionError")
                    and not t.get("pendingInstruction")
                ):
                    done += 1
                    continue
                issue = problem(t, self.b.prefs) if t else ("disconnected", 5)
                if t and not issue and t.get("state") == "queued":
                    for dep in t.get("plan", {}).get("after", []):
                        parent = self.b.tasks.get(dep) or self.b.studio.results.get(dep)
                        if parent and self.b.delivered(parent):
                            continue
                        cause = (
                            problem(parent, self.b.prefs)
                            if parent
                            else ("disconnected", 5)
                        )
                        if cause:
                            issue = ("dependency", max(5, cause[1]))
                            break
                if issue:
                    reason, grace = issue
                    marker = (key, tid, reason)
                    seen.add(marker)
                    if now - self.since.setdefault(marker, now) >= grace:
                        target = (
                            "recovery"
                            if not t
                            else "report"
                            if tid not in self.b.tasks
                            else "get " + tid
                        )
                        issues.append(
                            dict(
                                id=tid,
                                reason=reason,
                                part=(t or {}).get("part"),
                                stage=(t or {}).get("state", (t or {}).get("status")),
                                http=(t or {}).get("http"),
                                inspect="seam control " + target,
                            )
                        )
                        if reason == "turn_review":
                            issues[-1].update(
                                turnProgress=t["turnProgress"], revision=t.get("revision", 0),
                                next="Inspect result, steer missing work or accept_short, then watch again.",
                            )
            row["done"] = done
            if issues:
                status = "attention"
            elif done == len(row["ids"]):
                if self.review_pending(row["ids"]):
                    if not row.get("reviewExpected"):
                        row["reviewExpected"] = True
                        dirty = True
                    continue
                report = self.b.control.runs.review(row["ids"])
                if set(row["ids"]) == set(report.get("ids", [])):
                    if not report.get("passed"):
                        issues.append(
                            dict(
                                reason="integration_failed",
                                inspect="seam control acceptance",
                            )
                        )
                elif row.get("reviewExpected"):
                    issues.append(
                        dict(
                            reason="integration_interrupted",
                            inspect="seam control acceptance",
                        )
                    )
                status = "attention" if issues else "completed"
            else:
                continue
            row.update(
                state=status, finished=int(time.time()), done=done, issues=issues
            )
            dirty = True
            if key in self.signals:
                self.signals.pop(key).set()
            self.b.control.activity.emit(
                "system",
                "Seam",
                "wake",
                ("任务完成" if status == "completed" else "需要处理")
                + " · "
                + row["actor"],
                {
                    "id": row["ids"][0] if len(row["ids"]) == 1 else "",
                    "plan": {"batch": row["batch"]},
                },
            )
        self.since = {k: v for k, v in self.since.items() if k in seen}
        if dirty:
            self.b.studio.save()
