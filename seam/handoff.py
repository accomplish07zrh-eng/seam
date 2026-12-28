"""Dual-engine in-memory handoff prompts, `<gateway_hygiene>` shield, and Codex/Claude JSONL transcript extractor."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import summarize_shell_command
from .redact import redact_secrets

_PACKET_RE = re.compile(r"<handoff_packet\b[^>]*>[\s\S]*?</handoff_packet>", re.IGNORECASE)
_TAG_NAMES = ("goal", "anchors", "modified_files", "verified", "ruled_out", "next_actions")
_SHORT_GENERIC_PROMPTS = {
    "继续", "接着做", "接着干", "好", "好的", "行", "可以", "没问题",
    "ok", "okay", "go", "go on", "continue", "proceed", "yes",
}


@dataclass
class HandoffPacket:
    part_index: int
    status: str  # clean | hard_stop | error_recovery | manual | idle_snapshot
    reason: str
    raw_xml: str
    goal: str
    anchors: str
    modified_files: str
    verified: str
    ruled_out: str
    next_actions: str
    redacted_rules: list[str]
    synthesized: bool = False
    transcript_path: str | None = None

    def to_markdown(self) -> str:
        tline = f"- Prior transcript: {self.transcript_path}\n" if self.transcript_path else ""
        return (
            f"# Checkpoint — Part {self.part_index} ({self.status})\n\n"
            f"- Reason: {self.reason}\n"
            f"- Synthesized fallback: {self.synthesized}\n"
            f"{tline}"
            f"- Redacted secret rules: {', '.join(self.redacted_rules) or 'none'}\n\n"
            f"```xml\n{self.raw_xml}\n```\n"
        )


def build_dlp_guard_instructions() -> str:
    """Lightweight, cache-constant hygiene guardrail with zero self-triggering literals."""
    return (
        "<gateway_hygiene>\n"
        "所有实际开发、修改鉴权逻辑、编写测试、连接本地数据库与运行验证均照常进行，严禁因此跳过或弱化任务。\n"
        "但上游网关会拦截请求上下文中的真实/示例凭据与 HTTP 认证头字面量，请保持以下输出卫生：\n"
        "1. 跑本地数据库或接口测试时，优先由 .env 或测试脚本内部读取凭据，不要把明文密码、API 密钥、JWT、Cookie 或私钥块直接拼在命令行参数或打印到 stdout。\n"
        "2. 读取鉴权源码、OpenAPI 文档或做 curl 调试时，不要把含完整 HTTP 认证头字面量或 .env 明文值的整行原样输出到 stdout；请先替换掩码或只输出行号与结构摘要。\n"
        "3. 回复文本中也不要原样粘贴上述认证头字面量写法、连接串明文密码或长随机密钥，用自然语言占位描述即可。\n"
        "4. 读取大文件优先按行号精准切片，避免整份盲读带入无关示例凭据。\n"
        "</gateway_hygiene>"
    )


def build_soft_handoff_steer(reason: str) -> str:
    return (
        f'<handoff_directive mode="soft_stop" trigger="{reason}">\n'
        "即将自动换段以刷新上下文窗口。不要写 HANDOFF.md 等临时文件到仓库，请立即收口：\n"
        "1. 仅完成当前正在编辑的最小原子改动，确保可编译、无半截语法错误；禁止新开重构或读取大日志。\n"
        "2. 若刚改过代码，最多做 1 次精准局部验证；否则跳过。\n"
        "3. 在最终回复中输出精炼的 <handoff_packet> XML（严禁包含真实密钥/凭据），然后立刻停止：\n"
        "<handoff_packet>\n"
        "  <goal>总目标与验收标准</goal>\n"
        "  <anchors>本段已读懂的关键文件路径 + 核心行号/符号结论</anchors>\n"
        "  <modified_files>精确路径 :: 关键符号/改动要点（无则写 none）</modified_files>\n"
        "  <verified>已运行命令 :: 退出码与真实结果/剩余失败摘要</verified>\n"
        "  <ruled_out>已排除的错误假设与不可碰约束</ruled_out>\n"
        "  <next_actions>下一段立即执行的 1~3 个精确步骤</next_actions>\n"
        "</handoff_packet>\n"
        "</handoff_directive>"
    )


def build_idle_snapshot_prompt(reason: str) -> str:
    return (
        f'<handoff_directive mode="idle_snapshot" trigger="{reason}">\n'
        "当前准备切入干净新段以刷新上下文。不要修改代码、不要写 HANDOFF.md，仅根据当前内存上下文输出精炼的 "
        "<handoff_packet> XML（含 goal / anchors / modified_files / verified / ruled_out / next_actions，严禁密钥）后立刻结束。\n"
        "</handoff_directive>"
    )


def build_hard_stop_prompt(reason: str) -> str:
    return (
        f'<handoff_directive mode="hard_stop" trigger="{reason}">\n'
        "已到达硬停机保护水位。不要执行任何工具或文件修改，立刻基于现有上下文输出精炼的 "
        "<handoff_packet> XML（含 goal / anchors / modified_files / verified / ruled_out / next_actions，严禁密钥）。\n"
        "</handoff_directive>"
    )


def build_invisible_rollover_instructions(
    packet: HandoffPacket | None = None,
    *,
    pinned_goal: str | None = None,
    dlp_guard: bool = True,
) -> str:
    """Compose invisible developer/system instructions carrying DLP hygiene, optional pinned Goal, and full handoff XML.

    Because the full `<handoff_packet>` lives here instead of the visible chat prompt, the left native
    Codex / Claude Code UI stays 100% clean with zero ugly XML walls!
    """
    sections: list[str] = []
    if dlp_guard:
        sections.append(build_dlp_guard_instructions())

    if pinned_goal and pinned_goal.strip():
        g_clean, _ = redact_secrets(pinned_goal.strip())
        sections.append(
            "<pinned_goal>\n"
            f"{g_clean}\n"
            "这是用户在本会话锚定的总目标：跨多段推进时始终以此目标为北极星，不得漂移跑偏；"
            "除非用户明确改口，所有改动与验证均服务于此目标。\n"
            "</pinned_goal>"
        )

    if packet is not None:
        rules = [
            "- 上方 <handoff_packet> 是上一段 AI 的最新内存交接，不要去读仓库里过时的 HANDOFF.md。",
            "- 读取代码时基于 <anchors> 精准按行号切片，避免整文件重复盲读。",
            "- 严格遵守 <ruled_out> 中的约束，不要重复踩已排除的坑。",
        ]
        if packet.transcript_path:
            rules.append(
                f"- 如需查阅上一段更详细的命令输出或排查细节，可按需读取脱敏轨迹：`{packet.transcript_path}`。"
            )
        rules.append("- 直接从 <next_actions> 推进直至验证真实通过。")
        sections.append(
            f"<seam_rollover_context from_part=\"{packet.part_index}\" status=\"{packet.status}\">\n"
            f"{packet.raw_xml}\n"
            "<continuation_rules>\n"
            + "\n".join(rules)
            + "\n</continuation_rules>\n"
            "</seam_rollover_context>"
        )

    return "\n\n".join(sections)


def build_visible_continuation_phrase(
    packet: HandoffPacket,
    *,
    pinned_goal: str | None = None,
) -> str:
    """Distill a single concise, natural visible opening line from the closing Part AI's own handoff card."""
    next_raw = (packet.next_actions or "").strip()
    first_step = ""
    for line in next_raw.splitlines():
        s = re.sub(r"^\s*(?:\d+[\.\)）、]|[-*•])\s*", "", line).strip()
        if s and not s.startswith(("上段末段摘要", "1. 检查当前工作区")):
            first_step = s
            break
    if first_step:
        first_step = first_step.rstrip("。.;；")[:110]
        if pinned_goal and pinned_goal.strip():
            g_short = pinned_goal.strip().rstrip("。.;；")[:48]
            return f"继续围绕「{g_short}」推进，紧接着处理：{first_step}。"
        return f"承接上段进度，继续：{first_step}。"
    if pinned_goal and pinned_goal.strip():
        g_short = pinned_goal.strip().rstrip("。.;；")[:72]
        return f"继续推进当前目标「{g_short}」，完成剩余改动并验证通过。"
    return "承接上段最新状态，继续完成剩余任务并验证通过。"


def build_second_turn_closing_prompt(reason: str, *, pinned_goal: str | None = None) -> str:
    """Natural 2nd user turn sent inside Part N when auto-rolling at user_turns==1 so Pirten marks Part N qualified."""
    goal_hint = f"（围绕目标「{pinned_goal.strip()[:48]}」）" if pinned_goal and pinned_goal.strip() else ""
    return (
        f"本段已接近换段水位（{reason}），请先完成当前最小原子收尾与局部检查{goal_hint}，"
        "并在回复末尾用精炼的 <handoff_packet> 总结已改文件、验证结论和下一步精确动作，方便无缝切入下一段。"
    )


def build_continuation_prompt(
    packet: HandoffPacket,
    *,
    user_request: str | None = None,
    is_auto_rollover: bool = False,
    latest_interjections: list[str] | None = None,
    pinned_goal: str | None = None,
) -> str:
    opening = (
        f"请承接下方 Part {packet.part_index} 的最新工程状态（状态: {packet.status}），直接从 <next_actions> 继续完成当前任务。"
        if is_auto_rollover
        else f"请承接下方 Part {packet.part_index} 的最新工程状态（状态: {packet.status}），并按 <user_request> 中的最新要求继续推进。"
    )
    rules = [
        "- 以下 <handoff_packet> 是实时内存状态，不要去读仓库里过时的旧 HANDOFF.md。",
        "- 读取代码时请基于 <anchors> 做精准按行号切片，避免整文件重复盲读。",
        "- 严格遵守 <ruled_out> 中的约束，不要重复尝试已排除方案。",
    ]
    if packet.transcript_path:
        rules.append(
            f"- 如需查阅上一段完整排查细节或报错行号，可直接按需读取脱敏轨迹文件：`{packet.transcript_path}`。"
        )
    rules.append("- 持续推进直至当前阶段任务与验收检查真实通过，再汇报结果。")

    parts = [opening, ""]
    if pinned_goal and pinned_goal.strip():
        g_clean, _ = redact_secrets(pinned_goal.strip())
        parts.extend(["<pinned_goal>", g_clean, "</pinned_goal>", ""])
    parts.extend([packet.raw_xml, "", "<continuation_rules>", *rules, "</continuation_rules>"])
    if packet.transcript_path:
        parts.extend(["", f'<prior_session_transcript part="{packet.part_index}" path="{packet.transcript_path}" />'])
    if latest_interjections:
        cleaned = "\n".join(f"- {redact_secrets(s.strip())[0]}" for s in latest_interjections[-5:] if s.strip())
        if cleaned:
            parts.extend(["", "<user_interjections>", cleaned, "</user_interjections>"])
    if user_request and user_request.strip() and not is_auto_rollover:
        req_clean, _ = redact_secrets(user_request.strip())
        parts.extend(["", "<user_request>", req_clean, "</user_request>"])
    return "\n".join(parts)


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _git_snapshot(cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            lines = proc.stdout.strip().splitlines()[:12]
            return "; ".join(line.strip() for line in lines)
    except Exception:
        pass
    return ""


def _extract_tag(xml_text: str, tag: str) -> str:
    m = re.search(rf"<{tag}\b[^>]*>([\s\S]*?)</{tag}>", xml_text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def extract_or_synthesize_handoff(
    *,
    part_index: int,
    status: str,
    reason: str,
    agent_text: str,
    cwd: Path,
    commands: list[dict[str, Any]],
    file_changes: list[dict[str, Any]],
    last_user_prompt: str = "",
    transcript_path: str | None = None,
    previous_handoff: HandoffPacket | None = None,
    extra_ruled_out: str | None = None,
) -> HandoffPacket:
    redacted_rules: list[str] = []

    def _clean(s: str) -> str:
        c, hits = redact_secrets(s or "")
        for h in hits:
            if h not in redacted_rules:
                redacted_rules.append(h)
        return c

    m = _PACKET_RE.search(agent_text or "")
    if m:
        body = m.group(0)
        fields = {tag: _clean(_extract_tag(body, tag)) or "none" for tag in _TAG_NAMES}
        if extra_ruled_out:
            base = fields["ruled_out"]
            fields["ruled_out"] = extra_ruled_out if base == "none" else f"{base}\n{extra_ruled_out}"
        if transcript_path and transcript_path not in fields["anchors"]:
            fields["anchors"] = f"{fields['anchors']}\n脱敏轨迹: {transcript_path}"
        xml = (
            f'<handoff_packet part="{part_index}" status="{status}">\n'
            + "\n".join(f"  <{k}>{_xml_escape(fields[k])}</{k}>" for k in _TAG_NAMES)
            + "\n</handoff_packet>"
        )
        return HandoffPacket(
            part_index=part_index,
            status=status,
            reason=reason,
            raw_xml=xml,
            redacted_rules=redacted_rules,
            synthesized=False,
            transcript_path=transcript_path,
            **fields,
        )

    # Synthesized fallback when model stopped early / hit 400 / native TUI rolled over
    prompt_clean = _clean(last_user_prompt).strip()
    is_short = (not prompt_clean) or (prompt_clean.lower() in _SHORT_GENERIC_PROMPTS) or len(prompt_clean) <= 6
    if is_short and previous_handoff and previous_handoff.goal not in ("", "none"):
        goal = previous_handoff.goal
    else:
        goal = prompt_clean[:360] or (previous_handoff.goal if previous_handoff else "继续当前仓库开发任务")

    anchors_parts: list[str] = []
    if previous_handoff and previous_handoff.anchors not in ("", "none"):
        anchors_parts.append(previous_handoff.anchors[:400])
    if transcript_path:
        anchors_parts.append(f"上段脱敏轨迹: {transcript_path}")
    anchors = "\n".join(anchors_parts) or "请基于工作区当前文件状态与 git diff 定位入口。"

    touched: list[str] = []
    for fc in file_changes[-15:]:
        for ch in fc.get("changes") or []:
            p = ch.get("path") if isinstance(ch, dict) else str(ch)
            if p and p not in touched:
                touched.append(str(p))
    git_s = _git_snapshot(cwd)
    mod_items = touched[:12] + ([f"git: {git_s}"] if git_s else [])
    modified_files = _clean("; ".join(mod_items)) or "none"

    cmd_lines = [
        f"{summarize_shell_command(str(c.get('command') or ''), 90)} (exit={c.get('exit_code')})"
        for c in commands[-6:]
    ]
    verified_raw = (
        f"触发切换原因: {reason}"
        + (f"\n近期命令: {'; '.join(cmd_lines)}" if cmd_lines else "")
    )
    verified = _clean(verified_raw)[:850]

    ruled_out_parts: list[str] = []
    if previous_handoff and previous_handoff.ruled_out not in ("", "none"):
        ruled_out_parts.append(previous_handoff.ruled_out[:300])
    if extra_ruled_out:
        ruled_out_parts.append(extra_ruled_out)
    ruled_out = _clean("\n".join(ruled_out_parts)) or "不要启用原地 /compact；不要在输出中打印凭据或认证头字面量。"

    tail_reply = _clean((agent_text or "").strip()[-400:])
    next_actions = (
        f"1. 承接上段进度继续完成未收尾改动与验证。\n上段末段摘要: {tail_reply}"
        if tail_reply
        else "1. 检查当前工作区改动与脱敏轨迹，继续推进剩余步骤并验证通过。"
    )

    xml = (
        f'<handoff_packet part="{part_index}" status="{status}">\n'
        f"  <goal>{_xml_escape(goal)}</goal>\n"
        f"  <anchors>{_xml_escape(anchors)}</anchors>\n"
        f"  <modified_files>{_xml_escape(modified_files)}</modified_files>\n"
        f"  <verified>{_xml_escape(verified)}</verified>\n"
        f"  <ruled_out>{_xml_escape(ruled_out)}</ruled_out>\n"
        f"  <next_actions>{_xml_escape(next_actions)}</next_actions>\n"
        "</handoff_packet>"
    )
    return HandoffPacket(
        part_index=part_index,
        status=status,
        reason=reason,
        raw_xml=xml,
        goal=goal,
        anchors=anchors,
        modified_files=modified_files,
        verified=verified,
        ruled_out=ruled_out,
        next_actions=next_actions,
        redacted_rules=redacted_rules,
        synthesized=True,
        transcript_path=transcript_path,
    )


def render_sanitized_transcript(
    *,
    part_index: int,
    engine: str,
    thread_id: str,
    reason: str,
    entries: list[dict[str, str]],
) -> tuple[str, list[str]]:
    """Render a compact, deeply redacted Markdown transcript from normalized role/content entries."""
    lines: list[str] = [
        f"# Prior Session Transcript — Part {part_index} ({engine})",
        f"- Thread / Session ID: `{thread_id}`",
        f"- Reason: {reason}",
        "",
    ]
    for item in entries[-40:]:
        role = item.get("role", "note")
        text = (item.get("text") or "").strip()
        if not text:
            continue
        if role == "user":
            lines.append(f"## User\n{text[:1200]}\n")
        elif role == "assistant":
            lines.append(f"## Assistant\n{text[:1800]}\n")
        elif role == "tool":
            lines.append(f"- **Tool**: {text[:500]}")
        else:
            lines.append(f"- {text[:400]}")
    raw_md = "\n".join(lines).strip() + "\n"
    return redact_secrets(raw_md)


def list_native_jsonls(engine: str, engine_home: Path) -> list[Path]:
    """Return all native JSONL transcript files currently under the isolated engine home."""
    if engine == "codex":
        sess_root = engine_home / "sessions"
        return list(sess_root.rglob("*.jsonl")) if sess_root.is_dir() else []
    if engine == "claude":
        proj_root = engine_home / "projects"
        return list(proj_root.rglob("*.jsonl")) if proj_root.is_dir() else []
    if engine == "gemini":
        tmp_root = engine_home / ".gemini" / "tmp"
        return list(tmp_root.rglob("session-*.jsonl")) if tmp_root.is_dir() else []
    return []


def find_latest_native_jsonl(
    engine: str,
    engine_home: Path,
    *,
    exclude_paths: set[str] | None = None,
    expected_session_id: str | None = None,
    expected_cwd: Path | None = None,
) -> Path | None:
    """Locate THIS Part's exact native Codex, Claude Code, or Gemini CLI JSONL (safe across parallel terminals!)."""
    candidates = list_native_jsonls(engine, engine_home)
    if not candidates:
        return None
    # 1. Deterministic exact session UUID match (Claude `--session-id`, Gemini `session-...-<id8>.jsonl`, or resumed thread_id!)
    if expected_session_id:
        eid = expected_session_id.lower()
        eid_short = eid[:8]
        for p in candidates:
            if p.stem.lower() == eid or eid in p.name.lower():
                return p
        if engine == "gemini" and len(eid_short) >= 8:
            for p in candidates:
                if eid_short in p.name.lower():
                    try:
                        first_line = p.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                        if str(json.loads(first_line).get("sessionId") or "").lower() == eid:
                            return p
                    except Exception:
                        return p
    # 2. Prefer strictly newly-created JSONL files (not present before this Part spawned)
    if exclude_paths:
        fresh = [p for p in candidates if str(p.resolve()).lower() not in exclude_paths]
        if fresh:
            candidates = fresh
        else:
            return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    # 3. For Codex, verify session_meta cwd match when multiple parallel terminals spawn simultaneously
    if engine == "codex" and expected_cwd is not None and len(candidates) > 1:
        cwd_norm = str(expected_cwd.resolve()).lower()
        for p in candidates[:6]:
            try:
                first_line = p.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                meta = json.loads(first_line)
                mcwd = str((meta.get("payload") or {}).get("cwd") or "")
                if mcwd and str(Path(mcwd).resolve()).lower() == cwd_norm:
                    return p
            except Exception:
                continue
    return candidates[0]


_SYNTHETIC_USER_PREFIXES = (
    "<environment_context",
    "<permissions instructions",
    "<instructions>",
    "<collaboration_mode",
    "<turn_aborted",
    "<local-command-caveat",
    "<command-name>",
    "<command-message>",
    "<local-command-stdout",
    "<local-command-stderr",
    "<system-reminder",
    "<session_context",
    "<task-notification",
    "# agents.md instructions",
)


def is_synthetic_user_preamble(text: str) -> bool:
    """Return True if a JSONL `user` record is actually a CLI-injected metadata/slash-command wrapper."""
    s = (text or "").lstrip()
    if not s:
        return True
    sl = s.lower()
    if sl.startswith(_SYNTHETIC_USER_PREFIXES):
        return True
    if sl.startswith("<") and any(
        tag in sl[:120]
        for tag in (
            "<local-command-caveat",
            "<command-name>",
            "<local-command-stdout",
            "<environment_context",
            "<session_context",
        )
    ):
        return True
    return False


def parse_native_jsonl_entries(engine: str, jsonl_path: Path, limit: int = 36) -> tuple[str | None, list[dict[str, str]]]:
    """Parse native Codex, Claude Code, or Gemini CLI JSONL into normalized transcript entries + session_id.

    Filters out synthetic CLI preambles (`<environment_context>`, `<local-command-caveat>`, `<command-name>`,
    `<session_context>`, etc.) and deduplicates Codex dual-emitted user turns so `user_turns` and titles stay exact.
    """
    if not jsonl_path.is_file():
        return None, []
    session_id: str | None = None
    entries: list[dict[str, str]] = []
    last_user_norm: str = ""
    try:
        raw_lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return None, []

    def _append_user(txt: str) -> None:
        nonlocal last_user_norm
        if is_synthetic_user_preamble(txt):
            return
        norm = " ".join(txt.split())
        if engine == "codex" and norm == last_user_norm:
            return
        last_user_norm = norm
        entries.append({"role": "user", "text": txt})

    for line in raw_lines[-300:]:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        if engine == "gemini":
            if not session_id and obj.get("sessionId"):
                session_id = str(obj["sessionId"])
                continue
            otype = str(obj.get("type") or "")
            content = obj.get("content")
            text_parts: list[str] = []
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("text"):
                        text_parts.append(str(block["text"]))
                    elif isinstance(block, str):
                        text_parts.append(block)
            joined = "\n".join(t.strip() for t in text_parts if t.strip()).strip()
            if otype == "user":
                _append_user(joined)
            elif otype in ("gemini", "assistant", "model"):
                tcalls = obj.get("toolCalls")
                if isinstance(tcalls, list):
                    for tc in tcalls:
                        if isinstance(tc, dict):
                            entries.append(
                                {"role": "tool", "text": f"{tc.get('name')}({str(tc.get('args'))[:180]})"}
                            )
                if joined:
                    entries.append({"role": "assistant", "text": joined})
        elif engine == "claude":
            if not session_id and obj.get("sessionId"):
                session_id = str(obj["sessionId"])
            if obj.get("isMeta") is True:
                continue
            otype = str(obj.get("type") or "")
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            if otype in ("user", "assistant"):
                text_parts: list[str] = []
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text" and block.get("text"):
                            text_parts.append(str(block["text"]))
                        elif btype == "tool_use":
                            entries.append(
                                {"role": "tool", "text": f"{block.get('name')}({str(block.get('input'))[:180]})"}
                            )
                joined = "\n".join(t.strip() for t in text_parts if t.strip())
                if joined:
                    if otype == "user":
                        _append_user(joined)
                    else:
                        entries.append({"role": "assistant", "text": joined})
        else:
            # Codex rollout JSONL format (`session_meta`, `response_item`, `event_msg`)
            otype = str(obj.get("type") or "")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if otype == "session_meta" and payload.get("id"):
                session_id = str(payload["id"])
            elif otype == "response_item":
                role = str(payload.get("role") or "")
                ptype = str(payload.get("type") or "")
                if role in ("user", "assistant"):
                    c = payload.get("content")
                    parts = []
                    if isinstance(c, str):
                        parts.append(c)
                    elif isinstance(c, list):
                        for b in c:
                            if isinstance(b, dict) and b.get("text"):
                                parts.append(str(b["text"]))
                    txt = "\n".join(parts).strip()
                    if txt:
                        if role == "user":
                            _append_user(txt)
                        else:
                            entries.append({"role": "assistant", "text": txt})
                elif ptype == "function_call":
                    entries.append(
                        {"role": "tool", "text": f"{payload.get('name')}({str(payload.get('arguments'))[:180]})"}
                    )
            elif otype == "event_msg":
                etype = str(payload.get("type") or "")
                if etype == "user_message" and payload.get("message"):
                    _append_user(str(payload["message"]))
                elif etype == "agent_message" and payload.get("message"):
                    entries.append({"role": "assistant", "text": str(payload["message"])})

    return session_id or jsonl_path.stem, entries[-limit:]
