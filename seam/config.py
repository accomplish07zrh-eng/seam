"""Configuration, dual-engine (Codex + Claude Code) binary discovery, thresholds, and shell summarizer."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .isolation import default_seam_home

EngineName = Literal["codex", "claude", "gemini"]

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")


@dataclass(frozen=True)
class SessionCap:
    """Upstream ceiling of one session: assistant turns (always <= calls, so turns bind) and input tokens."""

    calls: int
    tokens: int


# The only place that states Pirten's ceilings. Everything else is derived from here.
# Claude Code talks to GPT models, but its own client window stays near 250K.
SESSION_CAPS: dict[str, SessionCap] = {
    "codex": SessionCap(130, 400_000),
    "claude": SessionCap(130, 250_000),
    "gemini": SessionCap(140, 1_000_000),
}


@dataclass(frozen=True)
class HandoffThresholds:
    """Handoff watermarks (zero /compact). Use `thresholds_for` for an engine's own numbers."""

    idle_prerotate_calls: int = 75
    idle_prerotate_tokens: int = 185_000
    soft_calls: int = 85
    soft_tokens: int = 215_000
    hard_calls: int = 93
    hard_tokens: int = 235_000
    no_extra_call_calls: int = 97
    no_extra_call_tokens: int = 243_000

    def normalized(self) -> "HandoffThresholds":
        soft_calls = max(5, self.soft_calls)
        hard_calls = max(soft_calls + 2, self.hard_calls)
        idle_calls = min(soft_calls - 2, max(3, self.idle_prerotate_calls))
        no_extra_calls = max(hard_calls + 2, self.no_extra_call_calls)

        soft_tok = max(20_000, self.soft_tokens)
        hard_tok = max(soft_tok + 10_000, self.hard_tokens)
        idle_tok = min(soft_tok - 10_000, max(10_000, self.idle_prerotate_tokens))
        no_extra_tok = max(hard_tok + 5_000, self.no_extra_call_tokens)

        return HandoffThresholds(
            idle_prerotate_calls=idle_calls,
            idle_prerotate_tokens=idle_tok,
            soft_calls=soft_calls,
            soft_tokens=soft_tok,
            hard_calls=hard_calls,
            hard_tokens=hard_tok,
            no_extra_call_calls=no_extra_calls,
            no_extra_call_tokens=no_extra_tok,
        )


def soft_choice(calls: int | None, tokens: int | None) -> tuple[int, int]:
    """A saved handoff point; 0 follows the engine. 85 / 215K was the old fixed default, never a choice."""
    calls, tokens = int(calls or 0), int(tokens or 0)
    return (0 if calls == 85 else calls, 0 if tokens == 215_000 else tokens)


def thresholds_for(engine: str, soft_calls: int = 0, soft_tokens: int = 0) -> HandoffThresholds:
    """Ask for the handoff at 85% of the cap, stop tool loops a little later, never spend the last few calls."""
    cap = SESSION_CAPS[engine]
    calls = max(25, min(cap.calls * 92 // 100, soft_calls or -(-cap.calls * 85 // 100)))
    tokens = max(100_000, min(cap.tokens * 92 // 100, soft_tokens or cap.tokens * 85 // 100))
    return HandoffThresholds(
        idle_prerotate_calls=max(5, calls - 10),
        idle_prerotate_tokens=max(80_000, tokens - cap.tokens * 12 // 100),
        soft_calls=calls,
        soft_tokens=tokens,
        hard_calls=min(cap.calls * 96 // 100, calls + 8),
        hard_tokens=min(cap.tokens * 96 // 100, tokens + cap.tokens * 7 // 100),
        no_extra_call_calls=min(cap.calls * 98 // 100, calls + 12),
        no_extra_call_tokens=min(cap.tokens * 98 // 100, tokens + cap.tokens * 11 // 100),
    ).normalized()


@dataclass
class BinaryInfo:
    engine: EngineName
    executable: str | None
    version: str
    source: str
    args_prefix: list[str] = field(default_factory=list)

    def base_cmd(self) -> list[str]:
        if not self.executable:
            return []
        return [self.executable, *self.args_prefix]


@dataclass
class SeamSessionConfig:
    cwd: Path
    engine: EngineName = "codex"
    seam_home: Path = field(default_factory=default_seam_home)
    thresholds: HandoffThresholds | None = None
    model: str | None = None
    effort: str | None = None
    sandbox: str = "danger-full-access"
    approval_policy: str = "never"
    collaboration_mode: str = "code"
    auto_continue: bool = True
    max_auto_rollovers: int = 5
    guard_two_turns: bool = True
    goal_enabled: bool = False
    pinned_goal: str = ""
    disable_auto_compact: bool = True
    dlp_guard: bool = True
    notify_on_complete: bool = True
    session_title: str | None = None
    codex_cmd: list[str] | None = None
    claude_cmd: list[str] | None = None
    gemini_cmd: list[str] | None = None


def _parse_version_key(version_text: str) -> tuple[int, int, int, int, str]:
    m = _SEMVER_RE.search(version_text or "")
    if not m:
        return (0, 0, 0, 0, "")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4) or ""
    is_stable = 1 if not pre else 0
    return (major, minor, patch, is_stable, pre)


def _probe_version(cmd: str | list[str], *, env: dict[str, str] | None = None) -> str:
    try:
        argv = [cmd, "--version"] if isinstance(cmd, str) else [*cmd, "--version"]
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=6,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0].strip() if out else "unknown"
    except Exception:
        return "unknown"


def discover_codex_binary() -> BinaryInfo:
    """Prefer newest local Codex Desktop native binary (`0.180+`), falling back to native npm/PATH binary."""
    candidates: list[tuple[str, str]] = []
    seen_lower: set[str] = set()

    def _add(path_str: str, source: str) -> None:
        key = path_str.lower()
        if key not in seen_lower and Path(path_str).is_file():
            seen_lower.add(key)
            candidates.append((path_str, source))

    if os.name == "nt":
        win_apps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        try:
            if win_apps.is_dir():
                for d in sorted(win_apps.glob("OpenAI.Codex_*"), reverse=True):
                    _add(str(d / "app" / "resources" / "codex.exe"), "codex-desktop-native")
        except Exception:
            pass
        # WindowsApps often blocks directory listing, so also inspect known package paths referenced in ~/.codex/config.toml
        global_cfg = Path.home() / ".codex" / "config.toml"
        if global_cfg.is_file():
            try:
                raw = global_cfg.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r"(OpenAI\.Codex_[A-Za-z0-9._-]+)", raw):
                    _add(str(win_apps / m.group(1) / "app" / "resources" / "codex.exe"), "codex-desktop-native")
            except Exception:
                pass
        # Also query Get-AppxPackage fallback if still no desktop candidate found
        if not candidates:
            try:
                ps = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", "(Get-AppxPackage OpenAI.Codex).InstallLocation"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                for line in (ps.stdout or "").splitlines():
                    loc = line.strip()
                    if loc:
                        _add(str(Path(loc) / "app" / "resources" / "codex.exe"), "codex-desktop-native")
            except Exception:
                pass

    for name in ("codex.exe", "codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            if os.name == "nt" and found.lower().endswith(".cmd"):
                # Resolve npm wrapper to native vendor codex.exe for clean ConPTY signal handling
                root = Path(found).parent
                native = (
                    root
                    / "node_modules"
                    / "@openai"
                    / "codex"
                    / "node_modules"
                    / "@openai"
                    / "codex-win32-x64"
                    / "vendor"
                    / "x86_64-pc-windows-msvc"
                    / "bin"
                    / "codex.exe"
                )
                if native.is_file():
                    _add(str(native), "npm-native")
            _add(found, "path")

    best: tuple[tuple[int, int, int, int, str], str, str, str] | None = None
    for exe, source in candidates:
        ver = _probe_version(exe)
        key = _parse_version_key(ver)
        if best is None or key > best[0]:
            best = (key, exe, ver, source)

    if best is None:
        return BinaryInfo(engine="codex", executable=None, version="not-found", source="missing")
    return BinaryInfo(engine="codex", executable=best[1], version=best[2], source=best[3])


def discover_claude_binary() -> BinaryInfo:
    """Discover local Claude Code CLI (`claude.exe` / `~/.local/bin/claude.exe`)."""
    candidates: list[tuple[str, str]] = []
    local_bin = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    if local_bin.is_file():
        candidates.append((str(local_bin), "local-bin"))
    for name in ("claude.exe", "claude.cmd", "claude"):
        found = shutil.which(name)
        if found and not any(c[0].lower() == found.lower() for c in candidates):
            candidates.append((found, "path"))

    best: tuple[tuple[int, int, int, int, str], str, str, str] | None = None
    for exe, source in candidates:
        ver = _probe_version(exe)
        key = _parse_version_key(ver)
        if best is None or key > best[0]:
            best = (key, exe, ver, source)

    if best is None:
        return BinaryInfo(engine="claude", executable=None, version="not-found", source="missing")
    return BinaryInfo(engine="claude", executable=best[1], version=best[2], source=best[3])


def discover_gemini_binary(seam_home: Path | None = None) -> BinaryInfo:
    """Discover Gemini CLI (`@google/gemini-cli`), preferring isolated `~/.seam/runtime/gemini` via direct node.exe."""
    home = (seam_home or default_seam_home()).resolve()
    node_bin = shutil.which("node.exe") or shutil.which("node")
    candidates: list[tuple[str, list[str], str]] = []
    seen: set[str] = set()

    def _add(exe: str, prefix: list[str], source: str) -> None:
        key = (exe + "|" + "|".join(prefix)).lower()
        if key not in seen and Path(exe).is_file():
            seen.add(key)
            # A portable build can find .\node.exe. ConPTY launches in the project directory.
            candidates.append((str(Path(exe).resolve()), prefix, source))

    # 1. Isolated seam-managed Gemini CLI runtime (direct `node bundle/gemini.js`, zero .cmd wrapper quirks)
    isolated_js = home / "runtime" / "gemini" / "node_modules" / "@google" / "gemini-cli" / "bundle" / "gemini.js"
    if node_bin and isolated_js.is_file():
        _add(node_bin, [str(isolated_js)], "seam-isolated-runtime")

    # 2. Global PATH fallback (resolving npm gemini.cmd to bundle/gemini.js when present)
    for name in ("gemini.exe", "gemini.cmd", "gemini"):
        found = shutil.which(name)
        if not found:
            continue
        if os.name == "nt" and found.lower().endswith(".cmd") and node_bin:
            bundle = Path(found).parent / "node_modules" / "@google" / "gemini-cli" / "bundle" / "gemini.js"
            if bundle.is_file():
                _add(node_bin, [str(bundle)], "npm-bundle")
                continue
        _add(found, [], "path")

    # Always probe with isolated GEMINI_CLI_HOME so `--version` NEVER touches global ~/.gemini!
    probe_env = dict(os.environ)
    iso_g_home = home / "gemini_home"
    iso_g_home.mkdir(parents=True, exist_ok=True)
    probe_env["GEMINI_CLI_HOME"] = str(iso_g_home)
    probe_env["NO_BROWSER"] = "1"

    best: tuple[tuple[int, int, int, int, str], str, list[str], str, str] | None = None
    for exe, prefix, source in candidates:
        ver = _probe_version([exe, *prefix], env=probe_env)
        key = _parse_version_key(ver)
        if best is None or key > best[0]:
            best = (key, exe, prefix, ver, source)

    if best is None:
        return BinaryInfo(engine="gemini", executable=None, version="not-found", source="missing")
    return BinaryInfo(
        engine="gemini",
        executable=best[1],
        version=best[3],
        source=best[4],
        args_prefix=best[2],
    )


def discover_seam_host_command() -> list[str] | None:
    """Locate split-pane TUI host: prefers authoritative Node ConPTY/xterm host (`host-node/host.mjs`).

    Legacy `host-rs` binary is only used if `SEAM_PREFER_RUST_HOST=1` is explicitly set or Node host is unavailable.
    """
    pkg_dir = Path(__file__).resolve().parent
    node_host = pkg_dir.parent / "host-node" / "host.mjs"
    node_mods = pkg_dir.parent / "host-node" / "node_modules"
    node_bin = shutil.which("node.exe") or shutil.which("node")
    node_cmd = [node_bin, str(node_host)] if (node_host.is_file() and node_mods.is_dir() and node_bin) else None

    prefer_rust = os.environ.get("SEAM_PREFER_RUST_HOST", "").strip().lower() in ("1", "true", "yes")
    if node_cmd and not prefer_rust:
        return node_cmd

    exe_name = "seam-host.exe" if os.name == "nt" else "seam-host"
    for candidate in (
        pkg_dir / "bin" / exe_name,
        pkg_dir.parent / "host-rs" / "target" / "release" / exe_name,
        pkg_dir.parent / "host-rs" / "target" / "debug" / exe_name,
    ):
        if candidate.is_file():
            return [str(candidate)]

    return node_cmd


def discover_seam_host_binary() -> Path | None:
    cmd = discover_seam_host_command()
    if not cmd:
        return None
    return Path(cmd[-1])


def unwrap_shell_command(raw_cmd: str) -> str:
    """Strip noisy Windows PowerShell / bash wrapper boilerplate so tool logs stay clean."""
    s = (raw_cmd or "").strip()
    if not s:
        return ""
    m = re.match(
        r"""^(?:['"]?[^'"]*?(?:pwsh|powershell)(?:\.exe)?['"]?)\s+(?:-(?:NoProfile|NoLogo|NonInteractive|ExecutionPolicy\s+\S+)\s+)*-(?:Command|c)\s+(.+)$""",
        s,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        inner = m.group(1).strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ('"', "'"):
            inner = inner[1:-1].strip()
        inner = inner.replace('`"', '"').replace('\\"', '"')
        return inner
    m2 = re.match(
        r"""^(?:/usr/bin/env\s+)?(?:['"]?(?:/bin/|/usr/bin/)?(?:bash|sh|zsh)['"]?)\s+-(?:lc|c)\s+(.+)$""",
        s,
        re.IGNORECASE | re.DOTALL,
    )
    if m2:
        inner = m2.group(1).strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ('"', "'"):
            inner = inner[1:-1].strip()
        return inner
    return s


def summarize_shell_command(raw_cmd: str, max_len: int = 120) -> str:
    """Condense unwrapped PowerShell/bash command into a compact single-line summary."""
    inner = unwrap_shell_command(raw_cmd)
    if not inner:
        return ""
    # Strip repeated PowerShell $var='...'; / $env:X='...'; preambles (including nested quote-joins)
    stripped = inner
    for _ in range(12):
        m = re.match(
            r"""^\s*['"]*(?:\$(?:env:)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*(?:'[^']*'|"[^"]*"|[^\s;]+)|(?:cd|Set-Location)\s+[^;\n]+)\s*;\s*""",
            stripped,
            re.IGNORECASE,
        )
        if not m:
            break
        stripped = stripped[m.end() :]
    one_line = re.sub(r"\s+", " ", stripped).strip()
    if len(one_line) > max_len:
        return one_line[: max_len - 1] + "…"
    return one_line
