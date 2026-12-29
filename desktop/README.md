# Seam Desktop 0.2.0 预览版

Windows x64 便携版解压后双击顶层 SeamDesktop.exe。源码版在项目目录运行 `seam desktop`。当前目录会出现在新建页，可改为任意本地工作目录。打开后在原生终端输入任务。AI 引擎沿用 Seam 的本机配置、密钥、代理和执行权限，可能直接修改工作目录，请仅选择可信项目。便携包不含 AI 引擎和凭据。Codex、Claude Code 需在本机安装，Gemini 支持 Seam 的独立运行时。WSL 需提前安装发行版。

## 使用

- Ctrl+Shift+T 新建，Ctrl+Shift+O 工作室，Ctrl+Shift+B 收起或展开侧栏。点击任务行进入终端，点击另一行右侧图标分屏。
- 关窗口只断开显示。重新打开即可接回仍在运行的终端。点击结束任务并再次确认才会终止对应进程。没有任务和窗口 90 秒后后台退出。
- 新建页的并行数一次打开指定数量的终端，共用选定的工作目录，不会自动拆任务或创建 Git 分支。任务数没有固定上限。Windows 可用物理内存低于 512 MiB 或剩余提交额度低于 1 GiB 时，新任务等待。已启动的编译进程不受此限制。
- 工作室只显示桌面后台管理的任务。历史页按完整 Seam ID 恢复可用的 AI 会话，跳过被其他进程占用的记录。重启电脑后需手动恢复，普通 Shell 进程无法跨重启保留。
- 右侧显示当前上下文、请求次数、助手回复和工具调用。计数以本地可见的日志为准，桌面端根据回车和会话日志估计手动提交次数，自动发送单独记录。达到交接阈值时，未满足两次手动提交或至少 16 次助手回复与工具调用的会话会提示人工处理。手动换段要二次确认。交接阈值和自动续接次数沿用原有配置，与并行数独立。
- 交接期间保留旧画面。显示最近的历史和原生终端快照，仅保留最近的交接摘要和截短记录。全屏程序可能自行清屏。
- 使用项目已有的密钥隔离和 DLP 功能。后台只监听本机。不要分享本地 Seam 数据目录、当前会话截图或日志中的敏感内容。

## 源码构建

在仓库根目录安装 `python -m pip install -e .`，在 host-node 目录运行 `bun install --frozen-lockfile`。安装 NSH 0.11.1 后，在仓库根目录执行 `seam desktop --dev`。构建 Windows 便携版需要 Node.js x64、Bun、Python、PyInstaller 和 NSH，执行 `pwsh -File desktop/package.ps1`。Windows 打包后的入口为 desktop/dist/SeamDesktop/SeamDesktop.exe。仅使用 NSH 编出的内部窗口程序需由启动器传入连接信息。

## 验证

运行 `nsh check desktop` 和 `python -m pytest -q`。桌面测试需要 Node 和 host-node 依赖，使用本地 PTY 和离线数据，不使用模型额度。
