# seam

**Dual-engine (`Codex` + `Claude Code`) 100% isolated native split-pane terminal, live loopback DLP proxy, automatic multi-Part rollover, and external AI subagent platform (MCP + ACP).**

## Highlights (v0.1.1)

- **Live Dual-Native Split-Screen Launcher (`seam`)**:
  - Opens BOTH real official **`codex.exe`** (Left 50%) and real official **`claude.exe`** (Right 50%) side by side divided by a crisp vertical line (zero API calls at startup, zero onboarding/trust popups).
  - Clicking either side (or pressing `1`/`2` or `←`/`→` + `Enter`) **adopts that already-running native CLI process in-place** (zero restart lag!) and unfolds the right vertical control dock.
- **100% Native CLI UI + Fully Mouse-Clickable Right Vertical Control Dock**:
  - Left ~78%: the literal official `codex.exe` or `claude.exe` running natively inside Windows ConPTY + `@xterm/headless`—not a single pixel recreated; all native rendering, Diffs, shortcuts, and `/` commands work 1:1.
  - Right ~22%: live clickable vertical control dock with `[-]`/`[+]` tuners for consecutive auto-rollovers & rollover call thresholds (persisted in `~/.seam/prefs.json`), one-click DLP shield toggle, model/effort cyclers, one-click `[立即换段]` / `[新会话]` / `[双引擎]` / `[段链路]` / `[清空]`, an inline mouse-wheel scrollable **Past Sessions list** (click any title to switch, click `[×]` to delete), and 1-click `[»]`/`[«]` collapse tab.
- **100% Physical Config Isolation (Zero Cross-Contamination)**:
  - Stores credentials strictly in `~/.seam/secrets.json` (never in Git).
  - Isolates Codex inside `~/.seam/codex_home` (`CODEX_HOME`) and Claude Code inside `~/.seam/claude_home` (`CLAUDE_CONFIG_DIR` + `PreCompact` guard hook), stripping ambient `OPENAI_*` / `ANTHROPIC_*` / `CODEX_*` / `CLAUDE_*` env vars so your global `~/.codex`, `~/.claude`, and Codex Desktop CC-Switch remain completely untouched.
- **Live Loopback Transparent Proxy (HTTP/SSE + WebSocket + Anthropic Messages)**:
  - Child CLIs only receive `SEAM_PROXY_MANAGED`; the proxy injects the real upstream key solely in memory when forwarding to upstream.
  - Real-time last-millisecond code-safe DLP scrubbing on outbound `input`/`messages` payloads (local auth/DB tests run completely real while secrets & `Authorization: Bearer ...` literals are scrubbed before hitting the gateway).
  - Unified dual-engine usage accounting + instant HTTP 400 detection & automatic clean Part rollover.
- **External AI Subagent Ready (MCP + ACP)**:
  - `seam mcp-server` — native MCP Server over stdio for AGY, Claude Code, Codex, Cursor, Windsurf (async background turns + live `steer` + automatic rollover).
  - `seam acp` — standard Agent Client Protocol (ACP) over stdio for Zed, JetBrains, and ACP hosts.

## Quick Start

```powershell
# Editable install (exposes global `seam` command)
pip install -e D:\seam --no-build-isolation --no-deps

# Offline diagnostics & isolation check (zero API calls)
seam check

# Open dual-engine split launcher (Left: Codex | Right: Claude Code)
seam

# Jump straight into an engine
seam codex
seam claude

# Resume latest or trace any historical session / Part
seam -c
seam -r <id_or_suffix_or_title>
seam sessions
seam lineage <id>
seam delete <id>
seam clean

# Configure isolated upstream & API key (saved strictly to ~/.seam/secrets.json)
seam config --upstream https://api.pirten.com --api-key <key>

# Run as external AI subagent server
seam mcp-server
seam acp
```

## Workspace Hotkeys

| Key | Action |
| :--- | :--- |
| `F2` | Manual lossless handoff to Part `N+1` |
| `F3` | Open interactive session history & cross-engine search modal (`d` to delete) |
| `F4` | Toggle live DLP redaction shield ON / OFF |
| `F5` | Return to dual-engine split launcher (`Codex \| Claude Code`) |
| `F6` | Open multi-Part lineage & branch picker |
| `F9` | Collapse / expand right vertical HUD sidebar |
| `Ctrl+P` | Focus sidebar `:` command bar (`sessions`, `parts`, `new-part`, `dlp on/off`, `rename`, `delete`, `clean`, `home`) |
