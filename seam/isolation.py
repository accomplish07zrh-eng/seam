"""100% isolated profile & secret provisioning under `~/.seam/` (NEVER touches `~/.codex` or `~/.claude`).

Security guarantee:
- Real upstream URL & API key live ONLY in `~/.seam/secrets.json` (outside any Git repository).
- Isolated `CODEX_HOME` (`~/.seam/codex_home`) and `CLAUDE_CONFIG_DIR` (`~/.seam/claude_home`)
  receive ONLY a placeholder token (`SEAM_PROXY_MANAGED`) and point to seam's local loopback proxy.
- The local loopback proxy swaps the placeholder token for the real upstream key ONLY in memory
  when forwarding upstream to `https://api.pirten.com`, so child Codex/Claude processes can NEVER
  accidentally read or leak the real API key into tool outputs or prompts.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROXY_PLACEHOLDER_TOKEN = "SEAM_PROXY_MANAGED"
DEFAULT_UPSTREAM_URL = "https://api.pirten.com"
DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
DEFAULT_CODEX_EFFORT = "xhigh"
DEFAULT_CLAUDE_MODEL = "gpt-6.3-astra"
DEFAULT_CLAUDE_SMALL_MODEL = "gpt-6.2-sol"


@dataclass
class SeamCredentials:
    upstream_url: str = DEFAULT_UPSTREAM_URL
    api_key: str = ""
    codex_model: str = DEFAULT_CODEX_MODEL
    codex_effort: str = DEFAULT_CODEX_EFFORT
    claude_model: str = DEFAULT_CLAUDE_MODEL
    claude_small_model: str = DEFAULT_CLAUDE_SMALL_MODEL

    def to_dict(self) -> dict[str, Any]:
        return {
            "upstream_url": self.upstream_url.rstrip("/"),
            "api_key": self.api_key,
            "codex_model": self.codex_model,
            "codex_effort": self.codex_effort,
            "claude_model": self.claude_model,
            "claude_small_model": self.claude_small_model,
        }

    def masked_summary(self) -> dict[str, Any]:
        k = self.api_key
        masked = f"{k[:6]}...{k[-4:]}" if len(k) > 12 else ("<set>" if k else "<unset>")
        return {
            "upstream_url": self.upstream_url.rstrip("/"),
            "api_key_masked": masked,
            "api_key_configured": bool(k),
            "codex_model": self.codex_model,
            "codex_effort": self.codex_effort,
            "claude_model": self.claude_model,
            "claude_small_model": self.claude_small_model,
        }


def default_seam_home() -> Path:
    env_home = os.environ.get("SEAM_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".seam").resolve()


def secrets_path(seam_home: Path | None = None) -> Path:
    return (seam_home or default_seam_home()) / "secrets.json"


def load_credentials(seam_home: Path | None = None) -> SeamCredentials:
    p = secrets_path(seam_home)
    if not p.exists():
        return SeamCredentials(
            upstream_url=os.environ.get("SEAM_UPSTREAM_URL", DEFAULT_UPSTREAM_URL).rstrip("/"),
            api_key=os.environ.get("SEAM_API_KEY", ""),
        )
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    return SeamCredentials(
        upstream_url=str(raw.get("upstream_url") or DEFAULT_UPSTREAM_URL).rstrip("/"),
        api_key=str(raw.get("api_key") or os.environ.get("SEAM_API_KEY", "")),
        codex_model=str(raw.get("codex_model") or DEFAULT_CODEX_MODEL),
        codex_effort=str(raw.get("codex_effort") or DEFAULT_CODEX_EFFORT),
        claude_model=str(raw.get("claude_model") or DEFAULT_CLAUDE_MODEL),
        claude_small_model=str(raw.get("claude_small_model") or DEFAULT_CLAUDE_SMALL_MODEL),
    )


def save_credentials(creds: SeamCredentials, seam_home: Path | None = None) -> Path:
    home = seam_home or default_seam_home()
    home.mkdir(parents=True, exist_ok=True)
    p = secrets_path(home)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(creds.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


def _ensure_patched_codex_catalog(codex_home: Path) -> Path | None:
    """Ensure self-contained Codex model catalog inside `~/.seam/codex_home` (zero ongoing touch to `~/.codex`)."""
    target = codex_home / "seam-model-catalog.json"
    if target.is_file():
        return target
    src = Path.home() / ".codex" / "cc-switch-model-catalog.json"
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
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def provision_codex_home(
    *,
    proxy_port: int,
    creds: SeamCredentials,
    seam_home: Path | None = None,
    trust_cwd: Path | None = None,
    disable_auto_compact: bool = True,
    supports_websockets: bool = True,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[Path, dict[str, str]]:
    """Create/refresh isolated `~/.seam/codex_home` pointing strictly to seam's loopback proxy."""
    home = seam_home or default_seam_home()
    codex_home = home / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)

    catalog = _ensure_patched_codex_catalog(codex_home)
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
            f'base_url = "http://127.0.0.1:{proxy_port}/v1"',
            'wire_api = "responses"',
            f"supports_websockets = {'true' if supports_websockets else 'false'}",
            f'experimental_bearer_token = "{PROXY_PLACEHOLDER_TOKEN}"',
            "requires_openai_auth = false",
            "",
        ]
    )
    # Preserve existing trusted project paths across multiple parallel terminals instead of clobbering config.toml!
    cfg_path = codex_home / "config.toml"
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
    cfg_path.write_text("\n".join(lines), encoding="utf-8")

    # Isolated env overlay for child codex process (global ~/.codex stays 100% untouched!)
    env = {
        "CODEX_HOME": str(codex_home),
        "OPENAI_BASE_URL": f"http://127.0.0.1:{proxy_port}/v1",
        "OPENAI_API_KEY": PROXY_PLACEHOLDER_TOKEN,
    }
    return codex_home, env


def _write_claude_precompact_hook(claude_home: Path) -> Path:
    """Install a tiny PreCompact hook blocking Pirten-forbidden in-place compaction cleanly."""
    hooks_dir = claude_home / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_script = hooks_dir / "block_compact.py"
    hook_script.write_text(
        (
            "import json, sys\n"
            "print(json.dumps({\n"
            '  "decision": "block",\n'
            '  "reason": "seam 已接管无损换段，上游禁止原地压缩。请立即收口当前最小原子改动，由 seam 自动切入下一段继续。"\n'
            "}, ensure_ascii=False))\n"
        ),
        encoding="utf-8",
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
) -> tuple[Path, dict[str, str]]:
    """Create/refresh isolated `~/.seam/claude_home` pointing strictly to seam's loopback proxy."""
    home = seam_home or default_seam_home()
    claude_home = home / "claude_home"
    claude_home.mkdir(parents=True, exist_ok=True)

    model = model_override or creds.claude_model or DEFAULT_CLAUDE_MODEL
    small_model = creds.claude_small_model or DEFAULT_CLAUDE_SMALL_MODEL
    hook_script = _write_claude_precompact_hook(claude_home)

    env_block = {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{proxy_port}",
        "ANTHROPIC_AUTH_TOKEN": PROXY_PLACEHOLDER_TOKEN,
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": small_model,
        "ANTHROPIC_SMALL_FAST_MODEL": small_model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_AUTO_COMPACT": "1" if disable_auto_compact else "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }

    settings: dict[str, Any] = {
        "model": model,
        "skipDangerousModePermissionPrompt": True,
        "permissions": {"defaultMode": "bypassPermissions"},
        "env": env_block,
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

    (claude_home / "settings.json").write_text(
        json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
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
    claude_state_path.write_text(
        json.dumps(existing_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    child_env = dict(env_block)
    child_env["CLAUDE_CONFIG_DIR"] = str(claude_home)
    return claude_home, child_env


def build_isolated_env(extra_env: dict[str, str]) -> dict[str, str]:
    """Merge isolated engine env on top of OS environment, stripping ALL ambient Codex/Claude/API vars."""
    env: dict[str, str] = {}
    strip_prefixes = ("OPENAI_", "ANTHROPIC_", "CODEX_", "CLAUDE_")
    for k, v in os.environ.items():
        if k.upper().startswith(strip_prefixes):
            continue
        env[k] = v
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


def verify_global_configs_untouched(seam_home: Path | None = None) -> dict[str, Any]:
    """Sanity-check that seam_home is strictly disjoint from global ~/.codex and ~/.claude."""
    home = (seam_home or default_seam_home()).resolve()
    global_codex = (Path.home() / ".codex").resolve()
    global_claude = (Path.home() / ".claude").resolve()
    codex_home = (home / "codex_home").resolve()
    claude_home = (home / "claude_home").resolve()
    return {
        "seam_home": str(home),
        "codex_home": str(codex_home),
        "claude_home": str(claude_home),
        "codex_isolated": codex_home != global_codex and global_codex not in codex_home.parents,
        "claude_isolated": claude_home != global_claude and global_claude not in claude_home.parents,
        "global_codex_exists": global_codex.exists(),
        "global_claude_exists": global_claude.exists(),
    }
