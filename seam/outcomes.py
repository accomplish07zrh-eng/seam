"""Measured candidate selection and project-local notes from verified submissions."""
import os
import re
from pathlib import Path

from . import projects
from .redact import redact_text
from .vault import reveal, seal


def metric(plan, head, output):
    mode = plan.get("ranking")
    if mode == "score":
        values = re.findall(r"(?m)^SEAM_SCORE=(-?\d{1,10}(?:\.\d{1,8})?)[ \t]*\r?$", output)
        return float(values[0]) if len(values) == 1 else None
    if mode == "small":
        base = plan.get("start", plan["base"])
        stats = projects.git(plan["root"], "diff", "--numstat", "--no-ext-diff", "--no-textconv", base, head, "--")
        if not stats:
            return None
        total = 0
        for line in stats.splitlines():
            added, removed, _ = line.split("\t", 2)
            if not added.isdigit() or not removed.isdigit():
                return None
            total += int(added) + int(removed)
        return total
    return None


def candidates(home, eligible):
    rows, groups = [], {}
    for tid, task in eligible.items():
        plan = task["plan"]
        group = plan.get("batch") if plan.get("race") else None
        mode = plan.get("ranking")
        row = dict(id=tid, title=task["title"], root=plan["root"], cwd=task["cwd"], engine=task["engine"],
                   race=group, head=task.get("verifiedHead"), seconds=task.get("checkSeconds"), changed=task.get("changed"))
        rows.append(row)
        if not group or mode not in ("score", "small"):
            continue
        row.update(metric=task.get("metric"), ranking=mode, total=plan["total"])
        groups.setdefault(group, []).append(row)
    for group in groups.values():
        mode = group[0]["ranking"]
        reason = ""
        if len(group) != group[0]["total"]:
            reason = f"已通过 {len(group)}/{group[0]['total']}，等待其余候选"
        elif any(r["metric"] is None for r in group):
            reason = "缺少唯一的 SEAM_SCORE，需手动选择" if mode == "score" else "差异无法计行，需手动选择"
        else:
            for r in group:
                try:
                    projects.delivery_head(home, eligible[r["id"]])
                except (ValueError, OSError):
                    reason = "候选已变化，请重新验收"
                    break
        if not reason:
            ordered = sorted(group, key=lambda r: r["metric"], reverse=mode == "score")
            if ordered[0]["metric"] == ordered[1]["metric"]:
                reason = "最优值并列，需手动选择"
            else:
                ordered[0]["winner"] = True
        for r in group:
            r["rankingNote"] = reason
    return rows


def directory(plan):
    return os.path.normcase(str((Path(plan["root"])/plan["sub"]).resolve()))


def lessons(studio, key):
    return studio.options.get("lessons", {}).get(key, [])


def recall(studio, key):
    return "\n".join(reveal(v["note"]) for v in lessons(studio, key))[:2400]


def remember(studio, task, head, summary, sanitize):
    plan = task["plan"]
    key = directory(plan)
    lesson = ""
    if summary:
        lines = re.findall(r"(?m)^SEAM_LESSON=(.+)$", summary.last_assistant_text)
        if lines:
            lesson = lines[-1].strip()[:360]
    # Store short facts only. Neither model prompts, shell commands nor raw test logs are retained here.
    text = (f"{head[:10]} · {plan.get('workflow') or '任务'} · {task['engine']} · "
            f"验收通过 · 返工 {task.get('repairsUsed', 0)} 次")
    if plan.get("reviewer"):
        text += " · " + plan["reviewer"] + (" 终端复测" if plan.get("nativeReview") else " 文本审查")
    if task.get("lastFailure"):
        text += " · 曾遇到 " + task["lastFailure"]
    if lesson:
        text += " · " + lesson
    note = seal(redact_text(sanitize(task["id"], text)))
    entries = [v for v in lessons(studio, key) if v["head"] != head]
    studio.options.setdefault("lessons", {})[key] = [dict(head=head, note=note), *entries[:19]]
    studio.save()
