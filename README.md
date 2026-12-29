# seam

## Seam Desktop • Windows x64 预览版 0.2.14

在仓库中运行 `seam desktop` 打开 NSH 工作室，原有 `seam` 命令仍使用字符界面。
支持三引擎原生终端、双分屏、批量启动、后台运行和历史恢复。工作室支持最多四排实时终端预览，逐排交错轮转。新建并行任务没有固定路数上限。每路独立设置自由或任务模式、自动续接上限和触发条件。
[构建与使用说明](desktop/README.md)

0.2.14 支持用空行分隔多行任务，自动计算路数。可混合引擎、设置并发、按前置关系接力，并在独立分支上继承已提交的代码。

0.2.13 修复桌面版交接卡被手动提交次数挡住的问题。达到阈值时可从第一条消息发起写卡，按原生会话日志确认消息数，再自动接续。

0.2.12 可在 API 设置中选择协议、测试连接、搜索模型并保存默认模型。新增 Chat Completions 转接。历史会话支持筛选、单条或批量移入回收站，也可以还原。

0.2.11 新建终端时，可在工作目录栏点击「选择文件夹」，也可手动输入或粘贴路径。

0.2.10 顶部胶囊跟随左栏开合移动，对齐工作区中心。可选动态波形反映终端输出、请求、授权提示和交接。悬停展开可切换动效，Ctrl+Shift+J 循环定位待处理任务。

0.2.9 新增按任务创建独立工作树、逐路分工、夜间恢复、命令面板及联合验收。默认保留手动发送首条指令。Windows 将本地密钥迁移到当前用户的 DPAPI 保护下。顶部运行概况汇总待处理任务、内存排行和交接次数。并行总览支持固定、分组、拖动排序和紧凑显示。


**Tri-engine (`Codex` + `Claude Code` + `Gemini CLI`) 100% isolated native split-pane terminal, live loopback DLP proxy, zero-flash automatic multi-Part rollover, and external AI subagent platform (MCP + ACP).**

## Highlights (v0.1.5)

- **Live Tri-Native Split-Screen Launcher (`seam`)**:
  - Opens real official **`codex.exe`**, **`claude.exe`**, and isolated **`@google/gemini-cli`** side by side (zero API calls at startup, zero onboarding/trust/auth popups).
  - Clicking any pane (or pressing `1`/`2`/`3` or `←`/`→` + `Enter`) **adopts that already-running native CLI process in-place** and unfolds the 4-layer clickable right dock.
- **100% Native CLI UI + 4-Layer Progressive Vertical Dock**:
  - Left ~78%: literal official Codex / Claude Code / Gemini CLI running inside Windows ConPTY + `@xterm/headless` with zero-flash double-buffered rollover (`seamless_swap`), width-safe ANSI scrollback clipping, and guaranteed TCP flush on exit.
  - Right ~22%: vitals & cache/call/context gauges, live **"接续实况"** feed with anytime `[🎯Goal]` ⇄ `[🌊自由]` toggle, collapsible `⚙ 调节` drawer, inline scrollable **Past Sessions** with 0ms optimistic delete + 8s `[↩ 撤销]` trash restore, and `F10` / `[复制]` mouse-capture pause for native drag-to-copy.
- **100% Physical Config Isolation (Zero Cross-Contamination)**:
  - Stores per-engine credentials in `~/.seam/secrets.json` or a named profile under `~/.seam/profiles/` (never in Git); each of Codex, Claude Code and Gemini has its own endpoint and key. Configure them in the desktop API settings.
  - Isolates Codex in `~/.seam/codex_home` (`CODEX_HOME`), Claude Code in `~/.seam/claude_home` (`CLAUDE_CONFIG_DIR` + `PreCompact` hook), and Gemini CLI in `~/.seam/gemini_home` (`GEMINI_CLI_HOME`), stripping ambient `OPENAI_*` / `ANTHROPIC_*` / `CODEX_*` / `CLAUDE_*` / `GEMINI_*` / `GOOGLE_*` env vars so global `~/.codex`, `~/.claude`, and `~/.gemini` stay 100% untouched.
  - Dynamic proxy ports & models live strictly in per-process env/CLI args (never clobbered in shared `settings.json`), with atomic locked config writes and Windows Job Object process-tree cleanup.
- **Live Loopback Transparent Proxy (HTTP/SSE + WebSocket + Anthropic↔Responses Auto-Bridge + Gemini `/v1beta`)**:
  - Child CLIs only receive `SEAM_PROXY_MANAGED`; real per-engine keys are injected strictly in proxy RAM (`Authorization` / `x-api-key` / `x-goog-api-key`, stripping any `?key=` query param).
  - Built-in transparent **Anthropic `/v1/messages` ↔ OpenAI `/v1/responses` streaming bridge** (`thinking_delta`, `text_delta`, `tool_use`/`tool_result`, `max→xhigh`, `prompt_cache_key`, local `count_tokens` fallback) so Claude Code (`--effort max` by default) runs seamlessly even on Responses-only upstreams.
  - Real-time code-safe DLP scrubbing on `input` / `messages` / `contents` (preserving `thoughtSignature`, `encrypted_content`, and prompt-cache prefixes), micro-helper call filtering, strict WebSocket JSON `type == "response.create"` tracking, exclusive-proxy Codex `thread_id` binding for 16-way parallel terminals, and invisible Gemini `systemInstruction` handoff injection.
- **External AI Subagent Ready (MCP + ACP)**:
  - `seam mcp-server` — native MCP Server over stdio supporting `codex`, `claude`, and `gemini`, async turns, live `steer`, `seam_set_goal`, and undoable `seam_delete_session`.
  - `seam acp` — standard Agent Client Protocol (ACP) over stdio with aligned `dlp_on`/`dlp_off`/`goal_on`/`goal_off` mode switching.

## Quick Start

```powershell
# Editable install (exposes global `seam` command)
pip install -e D:\seam --no-build-isolation --no-deps

# Offline diagnostics & isolation check (zero API calls)
seam check

# Open tri-engine split launcher (Codex | Claude Code | Gemini CLI)
seam

# Jump straight into an engine
seam codex
seam claude
seam gemini

# Resume latest or trace any historical session / Part
seam -c
seam -r <id_or_suffix_or_title>
seam sessions
seam sessions --gemini
seam lineage <id>
seam delete <id>
seam clean

# Configure isolated upstream & per-engine API keys (saved strictly to ~/.seam/secrets.json)
seam config --upstream https://api.pirten.com --api-key <codex_key>
seam config --claude-upstream https://api.pirten.com --claude-api-key <claude_key>
seam config --gemini-api-key <gemini_key> --gemini-model gemini-4-neon-high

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
| `F5` | Return to tri-engine split launcher (`Codex \| Claude Code \| Gemini CLI`) |
| `F6` | Open multi-Part lineage & branch picker |
| `F9` | Collapse / expand right vertical HUD sidebar |
| `F10` | Toggle mouse capture ON / OFF (`[复制]` mode for effortless direct drag-to-copy) |
| `Ctrl+P` | Focus sidebar `:` command bar (`goal <目标\|off>`, `auto <N>`, `calls <N>`, `tokens <K>`, `undo`, `sessions`, `parts`, `new-part`, `dlp on/off`, `rename`, `delete`, `clean`, `home`) |
