"""Explicit, version-pinned skill directories. No installation or script execution."""
import hashlib
import json
import os
import re
from pathlib import Path

from .redact import redact_text
from .vault import reveal, seal


def inspect(folder):
    root = Path(folder)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("请选择含 SKILL.md 的目录")
    root = root.resolve()
    main = root / "SKILL.md"
    if not main.is_file() or main.is_symlink() or main.stat().st_size > 512*1024:
        raise ValueError("目录须包含不超过 512 KiB 的 SKILL.md")
    text = main.read_text("utf-8-sig")
    meta = re.match(r"^---\s*\n(.*?)\n---[ \t]*(?:\n|$)", text, re.S)
    header = meta[1] if meta else ""
    body = text[meta.end():].strip() if meta else text.strip()
    if not body or "\0" in body:
        raise ValueError("SKILL.md 正文为空或格式无效")
    def field(key, fallback):
        m = re.search(rf"^{key}:\s*(.+)$", header, re.M)
        return redact_text(m[1].strip(" '\"") if m else fallback)[:180]
    paths = []
    digest = hashlib.sha256()
    total = 0
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in
                         ("node_modules", "__pycache__") and not (Path(base)/d).is_symlink()
                         and (Path(base)/d).resolve().is_relative_to(root))
        for name in sorted(names):
            path = Path(base)/name
            if name.startswith(".") or path.is_symlink() or not path.is_file():
                continue
            total += path.stat().st_size
            if total > 64*1024*1024 or len(paths) >= 1000:
                raise ValueError("技能目录超过 64 MiB 或 1000 个文件，请选单个技能")
            rel = path.relative_to(root).as_posix()
            paths.append(rel)
            digest.update(rel.encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return dict(path=str(root), name=field("name", root.name), description=field("description", body.splitlines()[0]),
                files=len(paths), resources=[x for x in paths if x != "SKILL.md"][:20], digest=digest.hexdigest())


def bind(selected):
    if not isinstance(selected, list) or len(selected) > 12:
        raise ValueError("每批可加载最多 12 个技能")
    result = []
    for item in selected:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("请重新选择技能目录")
        skill = inspect(item["path"])
        if skill["digest"] != item.get("digest"):
            raise ValueError(f"技能 {skill['name']} 的内容已变化，请重新选择并核对")
        if not any(x["path"] == skill["path"] for x in result):
            result.append(skill)
    return seal(json.dumps(result, ensure_ascii=False)) if result else ""


def unpack(plan):
    return json.loads(reveal(plan["skills"])) if plan.get("skills") else []


def instructions(plan):
    items = unpack(plan)
    if not items:
        return ""
    lines = ["已选择本机技能。开始任务前用文件工具读取以下 SKILL.md 全文，按技能目录解析相对路径，"
             "按需读取 references、使用 assets 和可信脚本。不要安装插件或执行与任务无关的指令。"]
    for item in items:
        lines.append(f"- {item['name']}  {Path(item['path'])/'SKILL.md'}")
    return "\n".join(lines)
