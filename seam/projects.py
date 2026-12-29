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


def lane_head(home, row):
    plan, cwd, tid = row["plan"], Path(row["cwd"]), row["id"]
    if (cwd.resolve() != (home / "worktrees" / tid / plan["sub"]).resolve()
            or git(cwd, "branch", "--show-current") != "seam/" + tid
            or git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir") !=
            git(plan["root"], "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise ValueError("请核对工作树、分支和仓库")
    if git(cwd, "status", "--porcelain", "-uall"):
        raise ValueError(row["title"] + " 有未提交改动，请先提交")
    return git(cwd, "rev-parse", "HEAD")


def delivery_head(home, row):
    tip = lane_head(home, row)
    if row["plan"].get("strict") and tip != row.get("verifiedHead"):
        raise ValueError(row["title"] + " 尚未通过当前提交的单路验收，请重新验收")
    return tip


def inherit_commits(home, plan, parents):
    """Compute a clean starting tree without checking out or editing a parent's branch."""
    root = Path(plan["root"])
    start = plan["base"]
    inherited = []
    for row in parents:
        parent = row["plan"]
        tid = row["id"]
        if parent.get("root") != plan["root"]:
            raise ValueError("前置任务需要来自同一仓库的独立分支")
        tip = delivery_head(home, row)
        common = git(root, "merge-base", start, tip)
        if common == start:
            start = tip
        elif common != tip:
            try:
                tree = git(root, "merge-tree", "--write-tree", start, tip, timeout=180)
            except ValueError as exc:
                raise ValueError("继承前置代码时合并冲突，请先核对分支 " + tid) from exc
            start = git(root, "commit-tree", tree, "-p", start, "-p", tip, "-m", "Join Seam dependencies")
        inherited.append(dict(id=tid, head=tip))
    return dict(start=start, inherited=inherited)


def prepare(home, tid, plan):
    root = Path(plan["root"])
    branch = "seam/" + tid
    dest = home / "worktrees" / tid
    if dest.resolve().is_relative_to(root):
        raise ValueError("工作树不能创建在源仓库内")
    if not dest.exists():
        git(root,"worktree","add","-b",branch,str(dest),plan.get("start", plan["base"]),timeout=180)
    elif plan.get("inherited") and git(dest, "rev-parse", "HEAD") != plan["start"]:
        raise ValueError("已存在的工作树与前置提交不一致，请核对")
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


def changes(task, top=None):
    cwd, plan = task["cwd"],task["plan"]
    base = plan.get("start", plan.get("base","HEAD"))
    top = top or git(cwd,"rev-parse","--show-toplevel")
    names = set(git(top,"diff","--no-renames","--name-only","-z",base,"--").split("\0"))
    names.update(git(top,"ls-files","--others","--exclude-standard","-z","--full-name").split("\0"))
    return sorted(names-{""})


def inspect_tasks(tasks):
    files, errors, details = {}, {}, {}
    for task in tasks:
        if not task.get("plan",{}).get("root") or task["state"] in ("starting","queued"):
            continue
        try:
            tid = task["id"]
            root = Path(task["cwd"])
            top = Path(git(root, "rev-parse", "--show-toplevel"))
            files[tid] = changes(task, top)
            status = git(root, "status", "--porcelain", "--no-renames", "-uall", "-z")
            marks = []
            for name in files[tid][:80]:
                try:
                    marks.append((name, (top/name).stat().st_mtime_ns))
                except OSError:
                    marks.append((name, None))
            details[tid] = dict(dirtyCount=len(status.rstrip("\0").split("\0")) if status else 0,
                                fingerprint=(task.get("identity"), status[:4000], marks))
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
    return {i:dict(changed=len(names), conflicts=conflicts[i][:12], filesChanged=names[:80], **details.get(i, {})) for i,names in files.items()} | {
        i:dict(gitError=v) for i,v in errors.items()}


def integrate(home, rows, command, key, env):
    """Validate all inputs before creating anything. Pin each reviewed branch tip."""
    if not rows:
        raise ValueError("请选择独立工作树任务")
    root = Path(rows[0]["plan"]["root"])
    base = git(root,"rev-parse","HEAD")
    tips=[]
    for row in rows:
        plan=row["plan"]
        if Path(plan["root"])!=root or plan["mode"] not in ("worktree","isolated"):
            raise ValueError("请选择同一个仓库的工作树")
        tip=delivery_head(home,row)
        if tip==plan["base"]:
            raise ValueError(row["title"]+" · 尚无新提交")
        if git(root,"merge-base",plan["base"],base)!=plan["base"]:
            raise ValueError("源分支已偏离任务基线，请核对")
        tips.append((row["title"],tip))
    dest=home/"integration"/key
    branch="seam/integration-"+key
    git(root,"worktree","add","-b",branch,str(dest),base,timeout=180)
    log=[]
    result=dict(cwd=str(dest),branch=branch,passed=False,base=base,log="",tips=tips)
    try:
        for title,tip in tips:
            log.append(title+"  "+tip[:10])
            git(dest,"merge","--no-ff","--no-edit","-m","Integrate "+tip[:10],tip,timeout=180)
            log[-1]+="  ✓"
        result["head"]=git(dest,"rev-parse","HEAD")
        result["stat"]=git(dest,"diff","--stat",base,"HEAD")[:5000]
        if command.strip():
            import tempfile
            with tempfile.TemporaryFile() as f:
                run=subprocess.run(command,cwd=dest,shell=True,env=env,timeout=1800,stdin=subprocess.DEVNULL,
                                   stdout=f,stderr=subprocess.STDOUT,creationflags=FLAGS)
                f.seek(max(0,f.tell()-32000))
                log.append(f.read().decode("utf8","replace"))
                log.append("退出码 "+str(run.returncode))
                status=git(dest,"status","--porcelain","-uall")
                result["passed"]=run.returncode==0 and not status and result["head"]==git(dest,"rev-parse","HEAD")
                if status:
                    log.append("验收目录发生变化，请核对\n"+status[:1000])
        else:
            log.append("仅完成试合并，未执行验收命令")
    except subprocess.TimeoutExpired:
        log.append("超时，请核对集成目录")
    except (ValueError,OSError) as e:
        log.append(str(e))
    result["log"]=redact_text("\n".join(log))
    return result


def push_verified(result):
    if not result.get("passed"):
        raise ValueError("验收通过后才能推送")
    cwd = result["cwd"]
    if git(cwd,"rev-parse","HEAD")!=result["head"] or git(cwd,"status","--porcelain","-uall"):
        raise ValueError("验收后目录已变化，请重新验收")
    git(cwd,"push","origin",result["head"]+":refs/heads/"+result["branch"],timeout=120)

