"""Git workspaces are created from immutable commits. Never change the source checkout."""
import os
import socket
import subprocess
from pathlib import Path

from .redact import redact_text

FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def git(cwd, *args, timeout=45):
    proc = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(cwd), *args],
                          env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")},
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, creationflags=FLAGS)
    if proc.returncode:
        raise ValueError(redact_text((proc.stderr or proc.stdout).decode("utf8","replace"))[:1200] or "Git 操作失败")
    return proc.stdout.decode("utf8","replace").rstrip("\r\n")


def project(cwd):
    top = Path(git(cwd, "rev-parse", "--show-toplevel")).resolve()
    return dict(root=str(top), base=git(top,"rev-parse","--verify","HEAD"), sub=str(Path(cwd).resolve().relative_to(top)))


def port_for(used):
    for port in range(41000, 65000):
        if port not in used:
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1",port))
                    return port
                except OSError:
                    pass
    raise ValueError("没有空闲的本机端口")


def prepare(home, tid, plan):
    root = Path(plan["root"])
    branch = "seam/" + tid
    dest = home / "worktrees" / tid
    if dest.resolve().is_relative_to(root):
        raise ValueError("工作树不能创建在源仓库内")
    if not dest.exists():
        git(root,"worktree","add","-b",branch,str(dest),plan["base"],timeout=180)
    if git(dest,"branch","--show-current") != branch or Path(git(dest,"rev-parse","--show-toplevel")).resolve()!=dest.resolve():
        raise ValueError("已有工作目录与任务不符")
    if git(root,"rev-parse","--path-format=absolute","--git-common-dir") != git(dest,"rev-parse","--path-format=absolute","--git-common-dir"):
        raise ValueError("工作树仓库不匹配")
    if plan["mode"]=="isolated":
        (home / "runtime" / tid / "tmp").mkdir(exist_ok=True,parents=True)
    return str(dest/plan["sub"])


def lane_env(home, tid, plan):
    if not plan.get("port"):
        return {}
    env = dict(SEAM_TASK_ID=tid,PORT=str(plan["port"]),SEAM_PORT=str(plan["port"]))
    if plan["mode"]=="isolated":
        root = home / "runtime" / tid
        env.update(TMP=str(root/"tmp"), TEMP=str(root/"tmp"), TMPDIR=str(root/"tmp"),
                   SEAM_DATA_DIR=str(root),SEAM_TEST_DB=str(root/"test.sqlite"))
    return env


def changes(task):
    cwd, plan = task["cwd"],task["plan"]
    base = plan.get("base","HEAD")
    top = git(cwd,"rev-parse","--show-toplevel")
    names = set(git(top,"diff","--no-renames","--name-only","-z",base,"--").split("\0"))
    names.update(git(top,"ls-files","--others","--exclude-standard","-z","--full-name").split("\0"))
    return sorted(names-{""})


def inspect_tasks(tasks):
    files, errors = {}, {}
    for task in tasks:
        if not task.get("plan",{}).get("root") or task["state"] in ("starting","queued"):
            continue
        try:
            files[task["id"]] = changes(task)
        except (ValueError,OSError,subprocess.TimeoutExpired):
            errors[task["id"]] = "无法核对 Git 变更"
    owners = {}
    for t in tasks:
        for name in files.get(t["id"],()):
            key = (t["plan"]["root"],name.casefold())
            owners.setdefault(key,[]).append(t["id"])
    conflicts = {i:[] for i in files}
    for (_,name),ids in owners.items():
        if len(ids)>1:
            for i in ids:
                conflicts[i].append(name)
    return {i:dict(changed=len(names), conflicts=conflicts[i][:12], filesChanged=names[:80]) for i,names in files.items()} | {
        i:dict(gitError=v) for i,v in errors.items()}

