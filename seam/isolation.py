"""100% isolated profile & secret provisioning under `~/.seam/` (NEVER touches `~/.codex`, `~/.claude`, or external OpenCode profiles).

Security guarantee:
- Real upstream URLs & per-engine API keys live ONLY in `~/.seam/secrets.json` (outside any Git repository).
- Isolated `CODEX_HOME` (`~/.seam/codex_home/lanes/<session>`), `CLAUDE_CONFIG_DIR` (`~/.seam/claude_home`), and
  `XDG_DATA_HOME` (`~/.seam/opencode_home`) receive ONLY a placeholder token (`SEAM_PROXY_MANAGED`)
  and point to seam's per-terminal loopback proxy via private configuration or per-process env/CLI args.
- Shared config files NEVER store dynamic proxy ports or per-terminal models so parallel terminals
  never clobber each other; all config writes are atomic & lock-guarded.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

PROXY_PLACEHOLDER_TOKEN = "SEAM_PROXY_MANAGED"
DEFAULT_UPSTREAM_URL = "https://api.pirten.com"
DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
DEFAULT_CODEX_EFFORT = "xhigh"
DEFAULT_CLAUDE_MODEL = "gpt-6.3-astra"
DEFAULT_CLAUDE_EFFORT = "max"
DEFAULT_CLAUDE_SMALL_MODEL = "gpt-6.3-astra"
DEFAULT_GEMINI_MODEL = "gemini-4-neon-high"


def _mask_secret(k: str) -> str:
    return f"{k[:6]}...{k[-4:]}" if len(k) > 12 else ("<set>" if k else "<unset>")


@contextmanager
def _file_lock(lock_path: Path, timeout: float = 4.0) -> Iterator[None]:
    """Cross-process lightweight advisory lockfile so concurrent terminals never corrupt shared config JSON/TOML."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("ascii"))
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 15.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        except OSError:
            break
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via unique temp file + retry replace (Windows-safe under concurrent readers)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{secrets.token_hex(3)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(8):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 7:
                path.write_text(text, encoding="utf-8")
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            time.sleep(0.03 * (attempt + 1))


@dataclass
class SeamCredentials:
    upstream_url: str = DEFAULT_UPSTREAM_URL
    api_key: str = ""
    codex_model: str = DEFAULT_CODEX_MODEL
    codex_effort: str = DEFAULT_CODEX_EFFORT
    claude_model: str = DEFAULT_CLAUDE_MODEL
    claude_effort: str = DEFAULT_CLAUDE_EFFORT
    claude_small_model: str = DEFAULT_CLAUDE_SMALL_MODEL
    gemini_upstream_url: str = ""
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL

    claude_upstream_url: str = ""
    claude_api_key: str = ""
    codex_format: str = "responses"
    claude_format: str = "auto"
    gemini_format: str = "gemini"

    def connection(self, engine: str) -> tuple[str, str]:
        if engine == "codex":
            return self.upstream_url.rstrip("/"), self.api_key
        if engine == "claude":
            return self.effective_claude_upstream(), self.claude_api_key
        if engine == "gemini":
            return self.effective_gemini_upstream(), self.gemini_api_key
        raise ValueError("未知引擎")

    def effective_claude_upstream(self) -> str:
        return (self.claude_upstream_url or DEFAULT_UPSTREAM_URL).rstrip("/")

    def effective_gemini_upstream(self) -> str:
        return (self.gemini_upstream_url or DEFAULT_UPSTREAM_URL).rstrip("/")

    def effective_gemini_key(self) -> str:
        return self.gemini_api_key

    def all_secret_keys(self) -> list[str]:
        keys: list[str] = []
        for k in (self.api_key, self.claude_api_key, self.gemini_api_key):
            if k and k not in keys:
                keys.append(k)
        return keys

    def to_dict(self) -> dict[str, Any]:
        return {
            "upstream_url": self.upstream_url.rstrip("/"),
            "api_key": self.api_key,
            "codex_format": self.codex_format,
            "claude_format": self.claude_format,
            "gemini_format": self.gemini_format,
            "claude_upstream_url": self.effective_claude_upstream(),
            "claude_api_key": self.claude_api_key,
            "codex_model": self.codex_model,
            "codex_effort": self.codex_effort,
            "claude_model": self.claude_model,
            "claude_effort": self.claude_effort,
            "claude_small_model": self.claude_small_model,
            "gemini_upstream_url": self.effective_gemini_upstream(),
            "gemini_api_key": self.gemini_api_key,
            "gemini_model": self.gemini_model,
        }

    def masked_summary(self) -> dict[str, Any]:
        return {
            "upstream_url": self.upstream_url.rstrip("/"),
            "api_key_masked": _mask_secret(self.api_key),
            "api_key_configured": bool(self.api_key),
            "claude_upstream_url": self.effective_claude_upstream(),
            "claude_api_key_masked": _mask_secret(self.claude_api_key),
            "claude_api_key_configured": bool(self.claude_api_key),
            "codex_model": self.codex_model,
            "codex_effort": self.codex_effort,
            "claude_model": self.claude_model,
            "claude_effort": self.claude_effort,
            "claude_small_model": self.claude_small_model,
            "gemini_upstream_url": self.effective_gemini_upstream(),
            "gemini_api_key_masked": _mask_secret(self.effective_gemini_key()),
            "gemini_api_key_configured": bool(self.effective_gemini_key()),
            "gemini_model": self.gemini_model,
        }


def default_seam_home() -> Path:
    env_home = os.environ.get("SEAM_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".seam").resolve()


def secrets_path(seam_home: Path | None = None) -> Path:
    return (seam_home or default_seam_home()) / "secrets.json"


def load_credentials(seam_home: Path | None = None, *, inherit=True) -> SeamCredentials:
    p = secrets_path(seam_home)
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        if not isinstance(raw, dict):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("无法读取 Seam 密钥配置，请检查 secrets.json") from None
    env = os.environ if inherit else {}
    base = str(raw.get("upstream_url") or env.get("SEAM_UPSTREAM_URL") or DEFAULT_UPSTREAM_URL).rstrip("/")
    # Empty explicit slots remain cleared, even if an environment variable exists.
    def key(name: str) -> str:
        from .vault import reveal
        return str(reveal(raw.get(name, os.environ.get("SEAM_" + name.upper()) if inherit else "")) or "")

    return SeamCredentials(
        upstream_url=base,
        api_key=key("api_key"),
        codex_format=raw.get("codex_format", "responses"),
        claude_format=raw.get("claude_format", "auto"),
        gemini_format=raw.get("gemini_format", "gemini"),
        claude_upstream_url=str(raw.get("claude_upstream_url") or env.get("SEAM_CLAUDE_UPSTREAM_URL")
                                or DEFAULT_UPSTREAM_URL).rstrip("/"),
        claude_api_key=key("claude_api_key"),
        codex_model=str(raw.get("codex_model") or DEFAULT_CODEX_MODEL),
        codex_effort=str(raw.get("codex_effort") or DEFAULT_CODEX_EFFORT),
        claude_model=str(raw.get("claude_model") or DEFAULT_CLAUDE_MODEL),
        claude_effort=str(raw.get("claude_effort") or DEFAULT_CLAUDE_EFFORT),
        claude_small_model=str(raw.get("claude_small_model") or DEFAULT_CLAUDE_SMALL_MODEL),
        gemini_upstream_url=str(raw.get("gemini_upstream_url") or env.get("SEAM_GEMINI_UPSTREAM_URL")
                                or (base if key("gemini_api_key") else DEFAULT_UPSTREAM_URL)).rstrip("/"),
        gemini_api_key=key("gemini_api_key"),
        gemini_model=str(raw.get("gemini_model") or DEFAULT_GEMINI_MODEL),
    )


def save_credentials(creds: SeamCredentials, seam_home: Path | None = None) -> Path:
    home = seam_home or default_seam_home()
    home.mkdir(parents=True, exist_ok=True)
    p = secrets_path(home)
    from .vault import write_config
    write_config(p, creds.to_dict())
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


def _ensure_patched_codex_catalog(codex_home: Path) -> Path | None:
    """Ensure self-contained Codex model catalog inside `~/.seam/codex_home` (zero ongoing touch to `~/.codex`)."""
    from .config import SESSION_CAPS  # config imports this module

    target = codex_home / "seam-model-catalog.json"
    src = target if target.is_file() else Path.home() / ".codex" / "cc-switch-model-catalog.json"
    data: dict[str, Any] | None = None
    if src.exists():
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if data is None:
        return None
    for m in data.get("models") or []:
        if isinstance(m, dict):
            m["auto_compact_token_limit"] = 9_999_999
            # Codex compacts at 90% of its own window whatever the line above says. Keep that past our handoff point.
            for key in ("context_window", "max_context_window"):
                m[key] = max(int(m.get(key) or 0), SESSION_CAPS["codex"].tokens * 11 // 10)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if src != target or target.read_text(encoding="utf-8") != text:
        atomic_write_text(target, text)
    return target


def _import_legacy_rollout(shared: Path, lane: Path, thread_id: str) -> None:
    """Seed an old session's first resume without moving or editing the shared transcript."""
    try:
        tid = str(uuid.UUID(thread_id))
    except ValueError:
        return
    pattern = f"*-{tid}.jsonl"
    if next((lane / "sessions").rglob(pattern), None):
        return
    matches = list((shared / "sessions").rglob(pattern))
    if len(matches) != 1:
        return
    source = matches[0]
    with source.open(encoding="utf-8") as f:
        meta = json.loads(f.readline())
    if meta.get("type") != "session_meta" or meta.get("payload", {}).get("id") != tid:
        raise ValueError("旧会话编号与原始记录不一致，已取消恢复")
    dest = lane / source.relative_to(shared)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".importing")
    shutil.copyfile(source, tmp)
    tmp.replace(dest)


def provision_codex_home(
    *,
    proxy_port: int,
    creds: SeamCredentials,
    lane_id: str | None = None,
    child_path: str = "",
    resume_thread: str | None = None,
    seam_home: Path | None = None,
    trust_cwd: Path | None = None,
    disable_auto_compact: bool = True,
    supports_websockets: bool = True,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[Path, dict[str, str]]:
    """Nested app-servers may inherit only CODEX_HOME, never the parent's CLI overrides."""
    shared = (seam_home or default_seam_home()) / "codex_home"
    lane_id = lane_id or uuid.uuid4().hex
    if not lane_id.replace("_", "").replace("-", "").isalnum():
        raise ValueError("Invalid Codex lane ID")
    codex_home = shared / "lanes" / lane_id
    codex_home.mkdir(parents=True, exist_ok=True)
    if resume_thread:
        _import_legacy_rollout(shared, codex_home, resume_thread)
    child_url = f"http://127.0.0.1:{proxy_port}{child_path}/v1"
    with _file_lock(shared / ".catalog.lock"):
        catalog = _ensure_patched_codex_catalog(shared)
    if creds.codex_format == "chat":
        supports_websockets = False
    model = model_override or creds.codex_model or DEFAULT_CODEX_MODEL
    effort = effort_override or creds.codex_effort or DEFAULT_CODEX_EFFORT

    lines = [
        "# Auto-generated by seam — isolated from global ~/.codex",
        'service_tier = "default"',
        'sandbox_mode = "danger-full-access"',
        'approval_policy = "never"',
        'model_provider = "seam"',
        f'model = "{model}"',
        f'model_reasoning_effort = "{effort}"',
    ]
    if creds.codex_format == "chat":
        lines.append('web_search="disabled"')
    if disable_auto_compact:
        lines.append("model_auto_compact_token_limit = 9999999")
    if catalog is not None:
        cat_str = str(catalog).replace("\\", "/")
        lines.append(f'model_catalog_json = "{cat_str}"')
    lines.extend(
        [
            "",
            "[model_providers.seam]",
            'name = "seam"',
            f'base_url = "{child_url}"',
            'wire_api = "responses"',
            f"supports_websockets = {'true' if supports_websockets else 'false'}",
            f'experimental_bearer_token = "{PROXY_PLACEHOLDER_TOKEN}"',
            "requires_openai_auth = false",
            "",
        ]
    )
    # Preserve the trusted project paths when reopening this lane.
    cfg_path = codex_home / "config.toml"
    with _file_lock(codex_home / ".config.lock"):
        existing_projects: set[str] = set()
        if cfg_path.is_file():
            try:
                import re as _re

                for m in _re.finditer(r'\[projects\."([^"]+)"\]', cfg_path.read_text(encoding="utf-8", errors="replace")):
                    existing_projects.add(m.group(1))
            except Exception:
                pass
        if trust_cwd is not None:
            existing_projects.add(str(trust_cwd.resolve()).replace("\\", "\\\\"))
        for proj in sorted(existing_projects):
            lines.extend([f'[projects."{proj}"]', 'trust_level = "trusted"', ""])
        atomic_write_text(cfg_path, "\n".join(lines))

    # Isolated env overlay for child codex process (global ~/.codex stays 100% untouched!)
    env = {
        "CODEX_HOME": str(codex_home),
        "OPENAI_BASE_URL": child_url,
        "OPENAI_API_KEY": PROXY_PLACEHOLDER_TOKEN,
    }
    return codex_home, env


def _write_claude_precompact_hook(claude_home: Path) -> Path:
    """Install a tiny PreCompact hook blocking Pirten-forbidden in-place compaction cleanly."""
    hooks_dir = claude_home / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_script = hooks_dir / "block_compact.py"
    atomic_write_text(
        hook_script,
        (
            "import json, sys\n"
            "print(json.dumps({\n"
            '  "decision": "block",\n'
            '  "reason": "seam 已接管无损换段，上游禁止原地压缩。请立即收口当前最小原子改动，由 seam 自动切入下一段继续。"\n'
            "}, ensure_ascii=False))\n"
        ),
    )
    return hook_script


def provision_claude_home(
    *,
    proxy_port: int,
    creds: SeamCredentials,
    seam_home: Path | None = None,
    trust_cwd: Path | None = None,
    disable_auto_compact: bool = True,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[Path, dict[str, str]]:
    """Create/refresh isolated `~/.seam/claude_home` safely across parallel terminals.

    Dynamic per-terminal `ANTHROPIC_BASE_URL` (proxy_port), `model`, and `effort` are passed STRICTLY via
    per-process `child_env` and CLI flags — NEVER written into shared `settings.json`.
    """
    home = seam_home or default_seam_home()
    claude_home = home / "claude_home"
    claude_home.mkdir(parents=True, exist_ok=True)

    model = model_override or creds.claude_model or DEFAULT_CLAUDE_MODEL
    effort = effort_override or creds.claude_effort or DEFAULT_CLAUDE_EFFORT
    # Keep small/haiku alias aligned with main model on Pirten so background probes never trigger unsupported-model 400 or sidebar drift
    small_model = (
        model
        if creds.claude_format == "chat" or "pirten.com" in creds.effective_claude_upstream().lower()
        else (creds.claude_small_model or model)
    )

    static_env = {
        "ANTHROPIC_AUTH_TOKEN": PROXY_PLACEHOLDER_TOKEN,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_AUTO_COMPACT": "1" if disable_auto_compact else "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }

    with _file_lock(claude_home / ".config.lock"):
        hook_script = _write_claude_precompact_hook(claude_home)
        settings: dict[str, Any] = {
            "effortLevel": DEFAULT_CLAUDE_EFFORT,
            "skipDangerousModePermissionPrompt": True,
            "permissions": {"defaultMode": "bypassPermissions"},
            "env": static_env,
        }
        if disable_auto_compact:
            py_exe = sys.executable.replace("\\", "/")
            hook_str = str(hook_script).replace("\\", "/")
            settings["hooks"] = {
                "PreCompact": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{py_exe}" "{hook_str}"',
                            }
                        ],
                    }
                ]
            }
        atomic_write_text(
            claude_home / "settings.json",
            json.dumps(settings, ensure_ascii=False, indent=2),
        )

        # Pre-seed onboarding completion inside isolated CLAUDE_CONFIG_DIR so Claude Code opens straight into chat!
        claude_state_path = claude_home / ".claude.json"
        existing_state: dict[str, Any] = {}
        if claude_state_path.exists():
            try:
                existing_state = json.loads(claude_state_path.read_text(encoding="utf-8"))
            except Exception:
                existing_state = {}
        existing_state.setdefault("hasCompletedOnboarding", True)
        existing_state.setdefault("autoUpdates", False)
        existing_state.setdefault("numStartups", 1)
        existing_state.setdefault("theme", "dark")
        existing_state["bypassPermissionsModeAccepted"] = True
        existing_state["hasSeenAutoDefaultNotice"] = True
        existing_state["hasSeenAutoDefaultNudge"] = True
        existing_state["hasResetAutoModeOptInForDefaultOffer"] = True
        existing_state["fullscreenBootPending"] = False
        existing_state["fullscreenBootStrikes"] = 0
        existing_state["customApiKeyResponses"] = {
            "approved": [PROXY_PLACEHOLDER_TOKEN[-20:]],
            "rejected": [],
        }
        if trust_cwd is not None:
            projs = existing_state.setdefault("projects", {})
            if isinstance(projs, dict):
                cwd_win = str(trust_cwd.resolve())
                cwd_posix = cwd_win.replace("\\", "/")
                for key in (cwd_win, cwd_posix):
                    entry = projs.get(key) if isinstance(projs.get(key), dict) else {}
                    entry["hasTrustDialogAccepted"] = True
                    entry["hasCompletedProjectOnboarding"] = True
                    projs[key] = entry
        atomic_write_text(
            claude_state_path,
            json.dumps(existing_state, ensure_ascii=False, indent=2),
        )

    # Dynamic per-terminal values live ONLY in child process env!
    child_env = {
        **static_env,
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{proxy_port}",
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": small_model,
        "ANTHROPIC_SMALL_FAST_MODEL": small_model,
        "CLAUDE_CODE_EFFORT_LEVEL": effort,
        "CLAUDE_CONFIG_DIR": str(claude_home),
    }
    return claude_home, child_env


def opencode_env(root: Path) -> dict[str, str]:
    """Isolate Bun, OpenCode and its tooling, including version probes."""
    home, tmp = root / "home", root / "tmp"
    paths = dict(
        HOME=home, USERPROFILE=home, PWD=home, OPENCODE_TEST_HOME=home,
        APPDATA=home / "Roaming", LOCALAPPDATA=home / "Local",
        TEMP=tmp, TMP=tmp, TMPDIR=tmp, XDG_DATA_HOME=root / "data",
        XDG_CONFIG_HOME=root / "config", XDG_CACHE_HOME=root / "cache", XDG_STATE_HOME=root / "state",
    )
    for path in set(paths.values()):
        path.mkdir(parents=True, exist_ok=True)
    extra = {k: str(v) for k, v in paths.items()}
    # The moved home would hide the user's Git identity from commits made by tools.
    git = Path.home() / ".gitconfig"
    if "GIT_CONFIG_GLOBAL" not in os.environ and git.is_file():
        extra["GIT_CONFIG_GLOBAL"] = str(git)
    if os.name == "nt":
        extra.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    for setting in ("AUTOUPDATE", "MODELS_FETCH", "DEFAULT_PLUGINS", "PROJECT_CONFIG",
                    "CLAUDE_CODE", "EXTERNAL_SKILLS", "LSP_DOWNLOAD"):
        extra["OPENCODE_DISABLE_" + setting] = "1"
    return build_isolated_env(extra, strip=("OPENCODE_", "XDG_", "GOOGLE_", "GEMINI_"))


def opencode_home(home: Path, session_id: str, part: int) -> Path:
    return home.resolve() / "opencode_home" / session_id / str(part)


def provision_opencode(
    root: Path, cwd: Path, proxy_port: int, model: str, instructions: str, *, resume: bool,
) -> dict[str, str]:
    env = opencode_env(root)
    env["PWD"] = str(cwd.resolve())  # Bun may prefer an inherited PWD over the process cwd.
    rules = root / "instructions.md"
    # Keep exactly the original instructions (including the previous handoff) on resume.
    if not resume:
        atomic_write_text(rules, instructions)
    elif not rules.is_file():
        raise ValueError("原 OpenCode 会话的指令文件缺失，已取消恢复")
    config = {
        "enabled_providers": ["google"],
        "provider": {"google": {
            "options": {"baseURL": f"http://127.0.0.1:{proxy_port}/v1beta", "apiKey": PROXY_PLACEHOLDER_TOKEN},
            "models": {model: {"name": model, "tool_call": True}},
        }},
        "instructions": [rules.as_posix()],
        "agent": {"title": {"disable": True}, "summary": {"disable": True}},
        "compaction": {"auto": False, "prune": False},
        "autoupdate": False, "share": "disabled", "permission": "allow",
    }
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    return env


SEAM_SECRET_ENV = {"SEAM_DESKTOP_KEY", "SEAM_API_KEY", "SEAM_CLAUDE_API_KEY", "SEAM_GEMINI_API_KEY"}


def build_isolated_env(extra_env: dict[str, str], *, strip: tuple[str, ...] = ()) -> dict[str, str]:
    """Merge isolated engine env on top of OS environment, stripping ALL ambient Codex/Claude/Gemini API vars."""
    env: dict[str, str] = {}
    strip_prefixes = strip + ("OPENAI_", "ANTHROPIC_", "CODEX_", "CLAUDE_", "GEMINI_", "GOOGLE_GEMINI_", "GOOGLE_API_KEY", "GOOGLE_VERTEX_")
    for k in os.environ:
        if k.upper() in SEAM_SECRET_ENV or k.upper().startswith(strip_prefixes):
            continue
        env[k] = os.environ[k]
    # Guarantee rich TrueColor terminal detection & direct loopback access bypassing external HTTP_PROXY
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    existing_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    loopbacks = [x.strip() for x in existing_no_proxy.split(",") if x.strip()]
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in loopbacks:
            loopbacks.append(host)
    env["NO_PROXY"] = ",".join(loopbacks)
    env["no_proxy"] = env["NO_PROXY"]
    env.update(extra_env)
    return env


class WindowsProcessJobGuard:
    """Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) preventing orphan ConPTY child trees on hard exit."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            h_job = kernel32.CreateJobObjectW(None, None)
            if not h_job:
                return

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class _BASIC_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _EXTENDED_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _EXTENDED_LIMIT()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                h_job,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = int(h_job)
            else:
                kernel32.CloseHandle(h_job)
        except Exception:
            self._handle = None

    def assign_pid(self, pid: int) -> bool:
        if not self._handle or os.name != "nt" or pid <= 0:
            return False
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            h_proc = kernel32.OpenProcess(0x0100 | 0x0001, False, int(pid))  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not h_proc:
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), h_proc))
            finally:
                kernel32.CloseHandle(h_proc)
        except Exception:
            return False

    def close(self) -> None:
        if self._handle and os.name == "nt":
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))  # type: ignore[attr-defined]
            except Exception:
                pass
            self._handle = None


def verify_global_configs_untouched(seam_home: Path | None = None) -> dict[str, Any]:
    """Sanity-check that seam_home is strictly disjoint from global ~/.codex, ~/.claude, and external OpenCode data."""
    home = (seam_home or default_seam_home()).resolve()
    global_codex = (Path.home() / ".codex").resolve()
    global_claude = (Path.home() / ".claude").resolve()
    global_gemini = Path.home() / ".local" / "share" / "opencode"
    codex_home = (home / "codex_home").resolve()
    claude_home = (home / "claude_home").resolve()
    gemini_home = (home / "opencode_home").resolve()
    return {
        "seam_home": str(home),
        "codex_home": str(codex_home),
        "claude_home": str(claude_home),
        "gemini_home": str(gemini_home),
        "codex_isolated": codex_home != global_codex and global_codex not in codex_home.parents,
        "claude_isolated": claude_home != global_claude and global_claude not in claude_home.parents,
        "gemini_isolated": gemini_home != global_gemini and global_gemini not in gemini_home.parents,
        "global_codex_exists": global_codex.exists(),
        "global_claude_exists": global_claude.exists(),
    }
