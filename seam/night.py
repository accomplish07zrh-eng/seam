"""Unattended operation. Never infer permission from activity or replay terminal input."""
import os
import time
from datetime import datetime
import re
import shutil

import psutil

DEFAULTS = dict(night=False, reserve=3072, retries=3, paused=False, disk=1024,
                perInput=0, perOutput=0, budget=0, cleanup=False)


def options(fields):
    values = {}
    for key, default in DEFAULTS.items():
        value = fields.get(key,default)
        if type(value) is not type(default) or (type(value) is int and not 0<=value<=10**8):
            raise ValueError("请检查运行设置中的数字")
        values[key]=value
    return values


def hold(prefs, memory, path):
    if prefs["paused"]:
        return "已暂停新任务"
    if memory and (memory["free"] < max(512,prefs["reserve"] if prefs["night"] else 0)
                   or memory["available"]<1024):
        return "可用内存偏低，等待释放后启动"
    if prefs["disk"] and shutil.disk_usage(path).free < prefs["disk"]*1048576:
        return "磁盘空间偏低，等待释放后启动"
    return ""


def sample(pids, previous):
    stats, latest = {}, {}
    now = time.monotonic()
    for pid in pids:
        try:
            root=psutil.Process(pid)
            children=root.children(recursive=True)
            rss=cpu=0
            programs=[]
            for proc in [root,*children]:
                try:
                    with proc.oneshot():
                        rss+=proc.memory_info().rss
                        times=proc.cpu_times()
                        key=(proc.pid,proc.create_time())
                        latest[key]=(now,times.user+times.system)
                        if key in previous:
                            then,used=previous[key]
                            cpu+=max(0,(latest[key][1]-used)/max(.01,now-then))
                        if proc!=root:
                            programs.append(proc.name())
                except psutil.Error:
                    continue
            stats[pid]=dict(rss=round(rss/1048576),cpu=round(100*cpu/(os.cpu_count() or 1),1),
                            children=len(children),programs=list(dict.fromkeys(programs))[:6])
        except psutil.Error:
            pass
    return stats, latest


def profile_path(home,name):
    if not name:
        return home
    if not re.fullmatch(r"[\w-]{1,32}",name):
        raise ValueError("档案名仅支持中英文、数字、下划线和短横线")
    return home / "profiles" / name


def profiles(home):
    root=home/"profiles"
    return sorted(p.name for p in root.iterdir() if (p/"secrets.json").exists()) if root.is_dir() else []


def report(studio,tasks):
    cutoff=time.time()-86400
    from .workflow import public_plan
    rows=[dict(id=i,**v) for i,v in studio.results.items() if v["at"]>=cutoff and i not in tasks]
    for row in rows:
        row["plan"] = public_plan(row.get("plan", {}))
    return dict(type="report",finished=sorted(rows,key=lambda t:-t["at"]),
                options=options(studio.options),profiles=profiles(studio.path.parent),
                handoffs=studio.handoffs(),at=datetime.now().strftime("%m-%d  %H:%M"))


def watch_services(pids):
    """Only track listeners that were observed as descendants in an isolated lane."""
    seen = {}
    for tid, pid in pids.items():
        try:
            children=psutil.Process(pid).children(recursive=True)
        except psutil.Error:
            continue
        for p in children:
            try:
                if p.environ().get("SEAM_TASK_ID")!=tid:
                    continue
                if any(c.status==psutil.CONN_LISTEN for c in p.net_connections("tcp")):
                    seen[(tid,p.pid,p.create_time())]=0
            except (psutil.Error,OSError):
                continue
    return seen


def retire_services(seen,closed,enabled):
    """Re-check PID birth, lane marker, listeners, clients and CPU before termination."""
    keep={}
    for key,last in seen.items():
        tid,pid,birth=key
        try:
            proc=psutil.Process(pid)
            if proc.create_time()!=birth:
                continue
            if tid not in closed:
                keep[key]=0
                continue
            if not enabled or proc.environ().get("SEAM_TASK_ID")!=tid:
                continue
            conns=proc.net_connections("inet")
            if not conns or any(c.status!=psutil.CONN_LISTEN for c in conns) or proc.children():
                keep[key]=0
                continue
            times=proc.cpu_times()
            cpu=times.user+times.system
            if not last or last[1]!=cpu:
                keep[key]=(time.monotonic(),cpu)
            elif time.monotonic()-last[0]<120:
                keep[key]=last
            else:
                proc.terminate()
        except (psutil.Error,OSError):
            continue
    return keep
