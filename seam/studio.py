"""Desktop recovery ledger. Sensitive queued drafts are protected by DPAPI on Windows."""
import json
import os
import subprocess
from datetime import date
from pathlib import Path

import psutil

from .isolation import atomic_write_text


def branch_at(cwd):
    """Branch name, detached commit, empty for a plain folder, None if unverified."""
    cwd = Path(cwd)
    if not any((root / ".git").exists() for root in (cwd, *cwd.parents)):
        return ""
    for args in (["symbolic-ref", "--short", "HEAD"], ["rev-parse", "--verify", "HEAD"]):
        try:
            p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=4,
                               env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        except (OSError, subprocess.TimeoutExpired):
            return None
        if p.returncode == 0:
            return p.stdout.decode("utf-8", "replace").strip()
    return None


def identity(cwd):
    if not any((p / ".git").exists() for p in (Path(cwd), *Path(cwd).parents)):
        return ""
    try:
        p = subprocess.run(["git","-C",str(cwd),"rev-parse","--path-format=absolute","--git-common-dir","HEAD"],
                           capture_output=True, timeout=5, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
                           env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")})
        if p.returncode == 0:
            return p.stdout.decode("utf8","replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def check_resume(saved, row, branch):
    if not row or row["session_id"] != saved["sid"] or row["engine"] != saved["engine"]:
        return "找不到对应的原会话"
    if row["active_elsewhere"]:
        return "其他进程正在使用"
    cwd = Path(saved["cwd"])
    if not cwd.is_dir() or Path(row["cwd"]).resolve() != cwd.resolve():
        return "工作目录已变更或不存在"
    if branch is None or saved.get("branch") is None:
        return "无法核对 Git 分支"
    if saved["branch"] != branch:
        return "分支已改变，当前为 " + (branch or "非 Git 目录")
    if saved.get("identity") and identity(cwd) != saved["identity"]:
        return "仓库或提交已变化，请先核对 " + saved["identity"].splitlines()[-1][:10]
    thread = row["latest_thread_id"]
    if not thread or thread.startswith("pending_") or row["latest_status"] != "active":
        return "没有可接回的原生会话"
    if saved["part"] != row["latest_part_index"] or saved["thread"] != thread:
        return "会话已换段或原生 ID 不匹配"
    return ""


class Studio:
    def __init__(self, home):
        self.path = home / "studio.json"
        self.warning = ""
        self.readonly = False
        self.daily = {}
        self.plans = {}
        self.layouts = {}
        self.queue = {}
        self.options = {}
        self.results = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.sessions = raw["sessions"]
            self.layout = raw["layout"]
            self.plans = raw.get("plans",{})
            self.layouts = raw.get("layouts",{})
            self.daily = raw.get("daily", {})
            self.queue = raw.get("queue", {})
            self.options = raw.get("options", {})
            self.results = raw.get("results", {})
            if not all(isinstance(v,dict) for v in (self.plans,self.layouts,self.queue,self.options,self.results,self.daily)):
                raise ValueError
            if not isinstance(self.sessions, dict) or not isinstance(self.layout, dict):
                raise ValueError
            for sid, item in self.sessions.items():
                if item["sid"] != sid or not all(k in item for k in
                        ("status", "id", "engine", "cwd", "thread", "part", "branch")):
                    raise ValueError
        except FileNotFoundError:
            self.sessions, self.layout = {}, {}
        except (OSError, ValueError, TypeError, KeyError):
            self.sessions, self.layout = {}, {}
            self.plans, self.layouts = {}, {}
            self.queue, self.options, self.results, self.daily = {}, {}, {}, {}
            self.readonly = True
            self.warning = "工作区清单无法读取，已保留原文件。可从历史页核对会话。"

    def save(self):
        if self.readonly:
            return
        try:
            atomic_write_text(self.path, json.dumps(dict(sessions=self.sessions, layout=self.layout, layouts=self.layouts, plans=self.plans, daily=self.daily, queue=self.queue, options=self.options, results=self.results),
                                                    ensure_ascii=False))
            self.warning = ""
        except OSError:
            self.warning = "工作区保存失败，请检查可用磁盘空间和目录权限"

    def enqueue(self, task, *, save=True):
        from .vault import seal
        data = {k: task[k] for k in ("id","engine","cwd","title","settings","goal","plan","firstPrompt")}
        data.update({k:task[k] for k in ("creator","lastActor","agentTurns","revision") if k in task})
        self.queue[task["id"]] = seal(json.dumps(data,ensure_ascii=False))
        if save:
            self.save()

    def dequeue(self, tid):
        if self.queue.pop(tid,None) is not None:
            self.save()

    def drafts(self):
        from .vault import reveal
        return [json.loads(reveal(item)) for item in self.queue.values()]

    def handoffs(self, increment=False):
        day = date.today().isoformat()
        if increment:
            self.daily = {day: self.daily.get(day, 0) + 1}
            self.save()
        return self.daily.get(day, 0)

    def track(self, task, part, thread, completed=False):
        sid = task["sid"]
        entry = dict(sid=sid, id=task["id"], engine=task["engine"], cwd=task["cwd"],
                     branch=task.get("branch"), part=part, thread=thread, status="completed" if completed else "pending")
        from .workflow import summary
        entry.update(identity=task.get("identity"), plan=task.get("plan", {}), repairsUsed=task.get("repairsUsed", 0),
                     lastFailure=task.get("lastFailure"), reviewUsed=task.get("reviewUsed", 0),
                     snapshot=summary({k:v for k,v in task.items() if k != "calls"}))
        entry.update({k:task[k] for k in ("creator","lastActor","agentTurns","revision") if k in task})
        if self.sessions.get(sid) != entry:
            self.sessions[sid] = entry
            self.save()

    def mark(self, sid, status):
        if sid in self.sessions:
            self.sessions[sid]["status"] = status
            self.save()

    def update_layout(self, fields, live, scope=""):
        valid = set(live) | {s["id"] for s in self.sessions.values() if s["status"] == "pending"}
        previous = self.layouts.get(scope,{}) if scope else self.layout
        layout = previous.copy()
        for name in ("sidebar", "inspector", "compact", "quietWave", "paused", "overview", "terminal"):
            if type(fields.get(name)) is bool:
                layout[name] = fields[name]
        for name in ("primary", "secondary", "pin"):
            if name in fields and (fields[name] == "" or fields[name] in valid):
                layout[name] = fields[name]
        if isinstance(fields.get("order"), list):
            layout["order"] = list(dict.fromkeys(i for i in fields["order"] if i in valid))
        if isinstance(fields.get("groups"), dict):
            layout["groups"] = {i: v.strip()[:24] for i, v in fields["groups"].items()
                                if i in valid and isinstance(v, str) and v.strip()}
        if layout != previous:
            if scope:
                self.layouts[scope]=layout
            else:
                self.layout = layout
            self.save()

    def candidates(self, history, live):
        branches = {}
        rows = []
        for sid, saved in list(self.sessions.items()):
            if saved["status"] != "pending" or sid in live:
                continue
            if sid not in history and (self.path.parent / "trash" / sid / "session.json").is_file():
                continue
            cwd = saved["cwd"]
            if cwd not in branches:
                branches[cwd] = branch_at(cwd)
            row = history.get(sid)
            reason = check_resume(saved, row, branches[cwd])
            rows.append(dict(sid=sid, engine=saved["engine"], cwd=cwd, branch=saved["branch"],
                             title=row["title"] if row else sid, part=saved["part"], snapshot=saved.get("snapshot", ""), reason=reason))
        return rows


def process_memory(pids):
    """MiB resident in each terminal and its own descendants. Never terminate a process."""
    result = {}
    for pid in set(pids):
        try:
            root = psutil.Process(pid)
            total = root.memory_info().rss
            for child in root.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except psutil.Error:
                    continue
            result[pid] = round(total / 1048576)
        except psutil.Error:
            continue
    return result


def launch_delay(m):
    if not m:
        return .12
    if m["free"] < 1024 or m["available"] < 2048:
        return 2.0
    if m["free"] < 2048 or m["available"] < 4096:
        return .65
    return .12
