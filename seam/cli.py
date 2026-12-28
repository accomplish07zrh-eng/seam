"""CLI entrypoint for `seam` — Tri-engine (Codex + Claude Code + Gemini CLI) split-pane terminal & MCP/ACP subagent host."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .acp_server import run_acp_server_cli
from .config import (
    EngineName,
    HandoffThresholds,
    discover_claude_binary,
    discover_codex_binary,
    discover_gemini_binary,
    discover_seam_host_command,
)
from .isolation import (
    default_seam_home,
    load_credentials,
    save_credentials,
    verify_global_configs_untouched,
)
from .mcp_server import run_mcp_server_cli
from .store import (
    delete_session_globally,
    find_session_globally,
    list_all_sessions,
    prune_empty_sessions,
)
from .workspace_host import WorkspaceSupervisor


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="seam",
        description="seam — Tri-engine (Codex + Claude Code + Gemini CLI) isolated native TUI + vertical HUD + MCP/ACP subagent",
    )
    p.add_argument("--version", action="version", version=f"seam {__version__}")
    p.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory (default: current dir)")
    p.add_argument("--seam-home", type=Path, default=None, help="Isolated seam home dir (default: ~/.seam)")
    p.add_argument("-c", "--continue", dest="continue_latest", action="store_true", help="Resume latest isolated seam session")
    p.add_argument("-r", "--resume", nargs="?", const="__LATEST__", default=None, help="Resume session by ID, suffix, thread_id, or title")
    p.add_argument("--no-dlp-guard", action="store_true", help="Start with real-time DLP shield disabled")
    p.add_argument("--max-auto-rollovers", type=int, default=None, help="Max consecutive automatic rollovers (default: saved pref or 5)")
    p.add_argument("--soft-calls", type=int, default=None, help="Soft rollover call threshold (default: saved pref or 85)")
    p.add_argument("--soft-tokens", type=int, default=None, help="Soft rollover input token threshold (default: 215000)")
    p.add_argument("command", nargs="?", default=None, help="Subcommand: codex | claude | gemini | continue | resume | sessions | lineage | delete | clean | check | config | mcp-server | acp")
    p.add_argument("args", nargs=argparse.REMAINDER, help="Subcommand arguments")
    return p


def _cmd_check(seam_home: Path) -> int:
    creds = load_credentials(seam_home)
    codex = discover_codex_binary()
    claude = discover_claude_binary()
    gemini = discover_gemini_binary(seam_home)
    host_cmd = discover_seam_host_command()
    iso = verify_global_configs_untouched(seam_home)
    out = {
        "seam_version": __version__,
        "isolation": iso,
        "credentials": creds.masked_summary(),
        "codex": {"executable": codex.executable, "version": codex.version, "source": codex.source},
        "claude": {"executable": claude.executable, "version": claude.version, "source": claude.source},
        "gemini": {
            "executable": gemini.executable,
            "args_prefix": gemini.args_prefix,
            "version": gemini.version,
            "source": gemini.source,
        },
        "split_pane_host": host_cmd,
        "sessions_count": len(list_all_sessions(seam_home, include_legacy=False)),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_config(seam_home: Path, args: list[str]) -> int:
    creds = load_credentials(seam_home)
    if not args:
        print(json.dumps(creds.masked_summary(), ensure_ascii=False, indent=2))
        return 0
    it = iter(args)
    for tok in it:
        if tok == "--upstream":
            creds.upstream_url = next(it).rstrip("/")
        elif tok == "--api-key":
            creds.api_key = next(it).strip()
        elif tok == "--codex-model":
            creds.codex_model = next(it).strip()
        elif tok == "--claude-model":
            creds.claude_model = next(it).strip()
        elif tok == "--claude-effort":
            creds.claude_effort = next(it).strip()
        elif tok == "--codex-effort":
            creds.codex_effort = next(it).strip()
        elif tok == "--gemini-upstream":
            creds.gemini_upstream_url = next(it).rstrip("/")
        elif tok == "--gemini-api-key":
            creds.gemini_api_key = next(it).strip()
        elif tok == "--gemini-model":
            creds.gemini_model = next(it).strip()
    saved = save_credentials(creds, seam_home)
    print(f"Saved isolated credentials to {saved}: {json.dumps(creds.masked_summary(), ensure_ascii=False)}")
    return 0


def _cmd_sessions(seam_home: Path, args: list[str]) -> int:
    eng: EngineName | None = None
    if "--codex" in args:
        eng = "codex"
    elif "--claude" in args:
        eng = "claude"
    elif "--gemini" in args:
        eng = "gemini"
    include_legacy = "--legacy" in args
    items = list_all_sessions(seam_home, engine=eng, include_legacy=include_legacy)
    if "--json" in args:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("(暂无 seam 独立会话记录)")
        return 0
    for idx, s in enumerate(items, 1):
        tag = {"claude": "CLAUDE", "gemini": "GEMINI"}.get(s["engine"], "CODEX ")
        print(
            f"{idx:>2}. [{tag}] {s['session_id']}  {s['parts_count']}段/{s['total_calls']}轮  "
            f"{s['title']}  ({s['cwd']})"
        )
    return 0


def _cmd_lineage(seam_home: Path, args: list[str]) -> int:
    if not args:
        print("用法: seam lineage <session_id | suffix | thread_id | 关键词>")
        return 2
    meta, _ = find_session_globally(args[0], seam_home=seam_home, include_legacy=False)
    if meta is None:
        print(f"未找到会话: {args[0]}")
        return 1
    st = json.loads((Path(meta["root"]) / "session.json").read_text(encoding="utf-8"))
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    seam_home = (ns.seam_home or default_seam_home()).expanduser().resolve()
    cmd = (ns.command or "").lower()
    sub_args: list[str] = list(ns.args or [])

    if cmd == "check":
        return _cmd_check(seam_home)
    if cmd == "config":
        return _cmd_config(seam_home, sub_args)
    if cmd == "sessions":
        return _cmd_sessions(seam_home, sub_args)
    if cmd == "lineage":
        return _cmd_lineage(seam_home, sub_args)
    if cmd in ("delete", "rm"):
        if not sub_args:
            print("用法: seam delete <session_id | suffix>")
            return 2
        try:
            meta = delete_session_globally(sub_args[0], seam_home=seam_home, force="--force" in sub_args)
            print(f"已删除会话 {meta['session_id']} ({meta['title']})")
            return 0
        except Exception as exc:
            print(f"删除失败: {exc}", file=sys.stderr)
            return 1
    if cmd in ("clean", "prune"):
        n = prune_empty_sessions(seam_home)
        print(f"已清理 {n} 个空会话。")
        return 0
    if cmd in ("mcp-server", "mcp"):
        return run_mcp_server_cli(seam_home=seam_home)
    if cmd == "acp":
        eng: EngineName = "gemini" if "--gemini" in sub_args else ("claude" if "--claude" in sub_args else "codex")
        return run_acp_server_cli(seam_home=seam_home, default_engine=eng)

    initial_engine: EngineName | None = None
    resume_query: str | None = None

    if cmd in ("codex", "claude", "gemini"):
        initial_engine = cmd  # type: ignore[assignment]
    elif cmd in ("continue", "c") or ns.continue_latest:
        items = list_all_sessions(seam_home, include_legacy=False)
        if items:
            resume_query = items[0]["session_id"]
    elif cmd in ("resume", "r") or ns.resume is not None:
        q = sub_args[0] if sub_args else (None if ns.resume == "__LATEST__" else ns.resume)
        if q:
            resume_query = q
        else:
            items = list_all_sessions(seam_home, include_legacy=False)
            if items:
                resume_query = items[0]["session_id"]

    thresholds = (
        HandoffThresholds(
            soft_calls=ns.soft_calls if ns.soft_calls is not None else 85,
            soft_tokens=ns.soft_tokens if ns.soft_tokens is not None else 215_000,
        ).normalized()
        if (ns.soft_calls is not None or ns.soft_tokens is not None)
        else None
    )
    sup = WorkspaceSupervisor(
        cwd=ns.cwd,
        seam_home=seam_home,
        initial_engine=initial_engine,
        resume_query=resume_query,
        thresholds=thresholds,
        max_auto_rollovers=ns.max_auto_rollovers,
        dlp_guard=not ns.no_dlp_guard,
    )
    return asyncio.run(sup.run())


if __name__ == "__main__":
    raise SystemExit(main())
