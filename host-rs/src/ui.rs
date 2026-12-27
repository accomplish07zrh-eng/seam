//! Calm flagship UI renderer for:
//! 1. Dual-engine split launcher (`Codex | Claude Code` divided by a crisp vertical line)
//! 2. Native Workspace (`Left ~80% Native CLI | Right ~20% Vertical HUD Sidebar`)
//! 3. Interactive Sessions & Lineage Modals + Sidebar Command Bar

use ratatui::layout::{Alignment, Constraint, Direction, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Clear, List, ListItem, Paragraph, Widget, Wrap};
use ratatui::Frame;
use serde::Deserialize;

use crate::pty_pane::PtyPane;

#[derive(Debug, Clone, Deserialize, Default)]
pub struct SessionItem {
    pub session_id: String,
    pub engine: String,
    pub title: String,
    #[serde(default)]
    pub cwd: String,
    #[serde(default)]
    pub parts_count: usize,
    #[serde(default)]
    pub total_calls: usize,
    #[serde(default)]
    pub updated_at: String,
    #[serde(default)]
    pub active_elsewhere: bool,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct EngineCardInfo {
    pub installed: bool,
    pub version: String,
    pub model: String,
    pub isolated_dir: String,
    #[serde(default)]
    pub recent_sessions: Vec<SessionItem>,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct LauncherState {
    pub cwd: String,
    pub codex: EngineCardInfo,
    pub claude: EngineCardInfo,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct PartChainEntry {
    pub part_index: usize,
    pub thread_id: String,
    pub status: String,
    pub api_calls: usize,
}

#[derive(Debug, Clone, Deserialize)]
pub struct HudState {
    pub engine: String,
    pub session_id: String,
    pub title: String,
    pub part_index: usize,
    pub stage: String,
    pub api_calls: usize,
    pub soft_calls: usize,
    pub input_tokens: usize,
    pub soft_tokens: usize,
    pub cache_pct: Option<usize>,
    pub auto_used: usize,
    pub auto_max: usize,
    pub dlp_guard: bool,
    pub redacted_hits: usize,
    pub ws_connected: bool,
    #[serde(default)]
    pub parts_chain: Vec<PartChainEntry>,
    #[serde(default)]
    pub notice: String,
    #[serde(default)]
    pub elapsed_sec: u64,
}

impl Default for HudState {
    fn default() -> Self {
        Self {
            engine: "codex".into(),
            session_id: String::new(),
            title: "新会话".into(),
            part_index: 1,
            stage: "idle".into(),
            api_calls: 0,
            soft_calls: 85,
            input_tokens: 0,
            soft_tokens: 215_000,
            cache_pct: None,
            auto_used: 0,
            auto_max: 5,
            dlp_guard: true,
            redacted_hits: 0,
            ws_connected: false,
            parts_chain: Vec::new(),
            notice: String::new(),
            elapsed_sec: 0,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScreenMode {
    Launcher,
    Workspace,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ModalMode {
    None,
    Sessions,
    Parts,
}

pub struct UiSnapshot<'a> {
    pub mode: &'a ScreenMode,
    pub launcher: &'a LauncherState,
    pub selected_side: usize, // 0 = Codex, 1 = Claude Code
    pub left_cursor: usize,   // 0 = New Session, 1.. = recent_sessions
    pub right_cursor: usize,
    pub hud: &'a HudState,
    pub show_sidebar: bool,
    pub cmd_bar_active: bool,
    pub cmd_bar_text: &'a str,
    pub modal: &'a ModalMode,
    pub modal_filter: &'a str,
    pub modal_cursor: usize,
    pub modal_all_engines: bool,
    pub all_sessions: &'a [SessionItem],
    pub parts_modal_items: &'a [PartChainEntry],
    pub toast: &'a str,
    pub pty: Option<&'a PtyPane>,
}

/// Helper widget drawing the live ConPTY virtual screen buffer cleanly into `area`.
struct PtyWidget<'a> {
    pty: &'a PtyPane,
}

impl<'a> Widget for PtyWidget<'a> {
    fn render(self, area: Rect, buf: &mut ratatui::buffer::Buffer) {
        self.pty.render_into(area, buf);
    }
}

pub fn workspace_layout(area: Rect, show_sidebar: bool) -> (Rect, Option<Rect>) {
    if !show_sidebar || area.width < 60 {
        return (area, None);
    }
    let side_w = area.width.clamp(60, 240);
    let hud_w: u16 = if side_w >= 130 { 30 } else { 26 };
    let chunks = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Min(30), Constraint::Length(hud_w)])
        .split(area);
    (chunks[0], Some(chunks[1]))
}

pub fn draw(f: &mut Frame, snap: &UiSnapshot<'_>) -> Option<(u16, u16)> {
    let area = f.area();
    let mut cursor_out: Option<(u16, u16)> = None;

    match snap.mode {
        ScreenMode::Launcher => draw_launcher(f, area, snap),
        ScreenMode::Workspace => {
            let (left_area, right_opt) = workspace_layout(area, snap.show_sidebar);
            if let Some(pty) = snap.pty {
                f.render_widget(PtyWidget { pty }, left_area);
                if *snap.modal == ModalMode::None && !snap.cmd_bar_active {
                    cursor_out = pty.cursor_position(left_area);
                }
            } else {
                let placeholder = Paragraph::new("正在启动隔离原生终端…")
                    .style(Style::default().fg(Color::DarkGray))
                    .alignment(Alignment::Center);
                f.render_widget(placeholder, centered_rect(40, 3, left_area));
            }
            if let Some(right_area) = right_opt {
                draw_sidebar(f, right_area, snap);
                if snap.cmd_bar_active && *snap.modal == ModalMode::None {
                    let cx = (right_area.x + 3 + snap.cmd_bar_text.chars().count() as u16)
                        .min(right_area.x + right_area.width.saturating_sub(2));
                    let cy = right_area.y + right_area.height.saturating_sub(2);
                    cursor_out = Some((cx, cy));
                }
            }
        }
    }

    match snap.modal {
        ModalMode::Sessions => draw_sessions_modal(f, area, snap),
        ModalMode::Parts => draw_parts_modal(f, area, snap),
        ModalMode::None => {}
    }

    cursor_out
}

fn draw_launcher(f: &mut Frame, area: Rect, snap: &UiSnapshot<'_>) {
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Length(3), Constraint::Min(12), Constraint::Length(2)])
        .split(area);

    // Top minimal header
    let header = Paragraph::new(Line::from(vec![
        Span::styled(" ✦ SEAM ", Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)),
        Span::styled("· 双引擎完全隔离工作台 · ", Style::default().fg(Color::DarkGray)),
        Span::styled(&snap.launcher.cwd, Style::default().fg(Color::Gray)),
    ]))
    .block(
        Block::default()
            .borders(Borders::BOTTOM)
            .border_style(Style::default().fg(Color::Rgb(55, 62, 78))),
    );
    f.render_widget(header, rows[0]);

    // Split body: Left Codex | Crisp Vertical Divider | Right Claude Code
    let cols = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage(50),
            Constraint::Length(1),
            Constraint::Percentage(50),
        ])
        .split(rows[1]);

    draw_engine_panel(
        f,
        cols[0],
        "C O D E X",
        "1",
        Color::Cyan,
        &snap.launcher.codex,
        snap.selected_side == 0,
        snap.left_cursor,
    );

    // Center crisp vertical divider line
    let divider_lines: Vec<Line> = (0..cols[1].height)
        .map(|_| Line::from(Span::styled("│", Style::default().fg(Color::Rgb(70, 78, 96)))))
        .collect();
    f.render_widget(Paragraph::new(divider_lines), cols[1]);

    draw_engine_panel(
        f,
        cols[2],
        "C L A U D E   C O D E",
        "2",
        Color::Rgb(245, 169, 127),
        &snap.launcher.claude,
        snap.selected_side == 1,
        snap.right_cursor,
    );

    // Bottom calm key hint bar
    let footer_txt = if !snap.toast.is_empty() {
        Line::from(Span::styled(format!(" {}", snap.toast), Style::default().fg(Color::Yellow)))
    } else {
        Line::from(vec![
            Span::styled(" ←/→ ", Style::default().fg(Color::Cyan)),
            Span::styled("切引擎  ", Style::default().fg(Color::DarkGray)),
            Span::styled("↑/↓ ", Style::default().fg(Color::Cyan)),
            Span::styled("选新建/过往会话  ", Style::default().fg(Color::DarkGray)),
            Span::styled("Enter ", Style::default().fg(Color::Cyan)),
            Span::styled("进入原生界面  ", Style::default().fg(Color::DarkGray)),
            Span::styled("1/2 ", Style::default().fg(Color::Cyan)),
            Span::styled("速启  ", Style::default().fg(Color::DarkGray)),
            Span::styled("F3 ", Style::default().fg(Color::Cyan)),
            Span::styled("全局追溯  ", Style::default().fg(Color::DarkGray)),
            Span::styled("Esc ", Style::default().fg(Color::Cyan)),
            Span::styled("退出", Style::default().fg(Color::DarkGray)),
        ])
    };
    let footer = Paragraph::new(footer_txt).block(
        Block::default()
            .borders(Borders::TOP)
            .border_style(Style::default().fg(Color::Rgb(55, 62, 78))),
    );
    f.render_widget(footer, rows[2]);
}

#[allow(clippy::too_many_arguments)]
fn draw_engine_panel(
    f: &mut Frame,
    area: Rect,
    title: &str,
    hotkey: &str,
    accent: Color,
    info: &EngineCardInfo,
    focused: bool,
    cursor: usize,
) {
    let inner = Rect {
        x: area.x + 2,
        y: area.y + 1,
        width: area.width.saturating_sub(4),
        height: area.height.saturating_sub(2),
    };
    if inner.width < 12 || inner.height < 6 {
        return;
    }

    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Length(6), Constraint::Min(4)])
        .split(inner);

    let marker = if focused { "▸ " } else { "  " };
    let title_style = if focused {
        Style::default().fg(accent).add_modifier(Modifier::BOLD)
    } else {
        Style::default().fg(Color::Gray)
    };
    let status_span = if info.installed {
        Span::styled(format!("● {}", info.version), Style::default().fg(Color::Green))
    } else {
        Span::styled("○ 未检测到本机 CLI", Style::default().fg(Color::Red))
    };

    let card_lines = vec![
        Line::from(vec![
            Span::styled(marker, title_style),
            Span::styled(title, title_style),
            Span::styled(format!("   [按 {hotkey} 速启]"), Style::default().fg(Color::DarkGray)),
        ]),
        Line::from(""),
        Line::from(vec![
            Span::styled("  引擎状态  ", Style::default().fg(Color::DarkGray)),
            status_span,
        ]),
        Line::from(vec![
            Span::styled("  默认模型  ", Style::default().fg(Color::DarkGray)),
            Span::styled(&info.model, Style::default().fg(Color::White)),
        ]),
        Line::from(vec![
            Span::styled("  隔离配置  ", Style::default().fg(Color::DarkGray)),
            Span::styled(&info.isolated_dir, Style::default().fg(Color::Rgb(130, 145, 175))),
        ]),
    ];
    f.render_widget(Paragraph::new(card_lines), chunks[0]);

    // Interactive action + recent sessions list
    let mut items: Vec<ListItem> = Vec::new();
    let new_selected = focused && cursor == 0;
    let new_style = if new_selected {
        Style::default().fg(Color::Black).bg(accent).add_modifier(Modifier::BOLD)
    } else {
        Style::default().fg(accent)
    };
    items.push(ListItem::new(Line::from(Span::styled(
        if new_selected { " ▸ + 新建独立隔离会话 (Enter) " } else { "   + 新建独立隔离会话" },
        new_style,
    ))));

    if info.recent_sessions.is_empty() {
        items.push(ListItem::new(Line::from(Span::styled(
            "   (暂无过往独立会话，回车即可开启)",
            Style::default().fg(Color::DarkGray),
        ))));
    } else {
        items.push(ListItem::new(Line::from(Span::styled(
            "   ── 过往会话（↑/↓ 选择直接续接）──",
            Style::default().fg(Color::DarkGray),
        ))));
        for (idx, s) in info.recent_sessions.iter().take(10).enumerate() {
            let row_idx = idx + 1;
            let sel = focused && cursor == row_idx;
            let short_title = truncate_chars(&s.title, inner.width.saturating_sub(20) as usize);
            let label = format!(
                " {} {}  ({}段·{}轮)",
                if sel { "▸" } else { "•" },
                short_title,
                s.parts_count,
                s.total_calls
            );
            let st = if sel {
                Style::default().fg(Color::Black).bg(accent)
            } else {
                Style::default().fg(Color::Gray)
            };
            items.push(ListItem::new(Line::from(Span::styled(label, st))));
        }
    }

    let list_block = Block::default()
        .borders(Borders::TOP)
        .border_style(Style::default().fg(if focused { accent } else { Color::Rgb(50, 56, 70) }));
    f.render_widget(List::new(items).block(list_block), chunks[1]);
}

fn draw_sidebar(f: &mut Frame, area: Rect, snap: &UiSnapshot<'_>) {
    let hud = snap.hud;
    let accent = if hud.engine == "claude" {
        Color::Rgb(245, 169, 127)
    } else {
        Color::Cyan
    };

    let block = Block::default()
        .borders(Borders::LEFT)
        .border_style(Style::default().fg(Color::Rgb(65, 74, 92)));
    let inner = block.inner(area);
    f.render_widget(block, area);

    if inner.width < 14 || inner.height < 10 {
        return;
    }

    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Min(8), Constraint::Length(3)])
        .split(inner);

    let bar_w = inner.width.saturating_sub(4).clamp(10, 22) as usize;
    let calls_pct = if hud.soft_calls > 0 {
        ((hud.api_calls * 100) / hud.soft_calls).min(100)
    } else {
        0
    };
    let tok_pct = if hud.soft_tokens > 0 {
        ((hud.input_tokens * 100) / hud.soft_tokens).min(100)
    } else {
        0
    };
    let calls_color = gauge_color(calls_pct);
    let tok_color = gauge_color(tok_pct);

    let engine_badge = if hud.engine == "claude" { "CLAUDE" } else { "CODEX" };
    let stage_line = match hud.stage.as_str() {
        "running" => Line::from(vec![
            Span::styled(" ● ", Style::default().fg(Color::Green)),
            Span::styled(format!("运行中 {}s", hud.elapsed_sec), Style::default().fg(Color::White)),
        ]),
        "rolling" => Line::from(vec![
            Span::styled(" ↻ ", Style::default().fg(Color::Yellow)),
            Span::styled("无感换段中…", Style::default().fg(Color::Yellow)),
        ]),
        _ => Line::from(vec![
            Span::styled(" ○ ", Style::default().fg(Color::DarkGray)),
            Span::styled("就绪 · 原生模式", Style::default().fg(Color::Gray)),
        ]),
    };

    let mut lines: Vec<Line> = vec![
        Line::from(vec![
            Span::styled(" ✦ SEAM · ", Style::default().fg(Color::White).add_modifier(Modifier::BOLD)),
            Span::styled(engine_badge, Style::default().fg(accent).add_modifier(Modifier::BOLD)),
        ]),
        Line::from(Span::styled(
            format!(" {}", truncate_chars(&hud.title, inner.width.saturating_sub(2) as usize)),
            Style::default().fg(Color::Gray),
        )),
        Line::from(Span::styled(
            format!(" id: {} · 独立隔离", short_id(&hud.session_id)),
            Style::default().fg(Color::DarkGray),
        )),
        Line::from(""),
        stage_line,
        Line::from(vec![
            Span::styled(" Part ", Style::default().fg(Color::DarkGray)),
            Span::styled(
                format!("{}", hud.part_index),
                Style::default().fg(accent).add_modifier(Modifier::BOLD),
            ),
            Span::styled(
                if hud.ws_connected { "  ● WS" } else { "  HTTP" },
                Style::default().fg(if hud.ws_connected { Color::Green } else { Color::DarkGray }),
            ),
        ]),
        Line::from(""),
        Line::from(vec![
            Span::styled(" 轮次 ", Style::default().fg(Color::DarkGray)),
            Span::styled(
                format!("{}/{}", hud.api_calls, hud.soft_calls),
                Style::default().fg(calls_color).add_modifier(Modifier::BOLD),
            ),
        ]),
        Line::from(Span::styled(
            format!(" {}", render_bar(calls_pct, bar_w)),
            Style::default().fg(calls_color),
        )),
        Line::from(vec![
            Span::styled(" 上下文 ", Style::default().fg(Color::DarkGray)),
            Span::styled(
                format!("{}K/{}K", hud.input_tokens / 1000, hud.soft_tokens / 1000),
                Style::default().fg(tok_color).add_modifier(Modifier::BOLD),
            ),
        ]),
        Line::from(Span::styled(
            format!(" {}", render_bar(tok_pct, bar_w)),
            Style::default().fg(tok_color),
        )),
        Line::from(vec![
            Span::styled(" 缓存 ", Style::default().fg(Color::DarkGray)),
            Span::styled(
                hud.cache_pct.map(|p| format!("{p}%")).unwrap_or_else(|| "--".into()),
                Style::default().fg(Color::Green),
            ),
            Span::styled("  续接 ", Style::default().fg(Color::DarkGray)),
            Span::styled(format!("{}/{}", hud.auto_used, hud.auto_max), Style::default().fg(Color::Gray)),
        ]),
        Line::from(vec![
            Span::styled(" 脱敏 ", Style::default().fg(Color::DarkGray)),
            Span::styled(
                if hud.dlp_guard { "ON" } else { "OFF" },
                Style::default().fg(if hud.dlp_guard { Color::Green } else { Color::Yellow }),
            ),
            Span::styled(
                format!(" (已洗 {} 处)", hud.redacted_hits),
                Style::default().fg(if hud.redacted_hits > 0 { Color::Cyan } else { Color::DarkGray }),
            ),
        ]),
    ];

    // Part lineage chain
    if !hud.parts_chain.is_empty() {
        lines.push(Line::from(""));
        lines.push(Line::from(Span::styled(" ── 段链路 ──", Style::default().fg(Color::DarkGray))));
        for p in hud.parts_chain.iter().rev().take(4).rev() {
            let dot = if p.status == "active" { "●" } else { "✓" };
            let st = if p.status == "active" { accent } else { Color::DarkGray };
            lines.push(Line::from(Span::styled(
                format!(" {dot} P{} · {}轮", p.part_index, p.api_calls),
                Style::default().fg(st),
            )));
        }
    }

    // Notice or shortcuts
    if !hud.notice.is_empty() || !snap.toast.is_empty() {
        let msg = if !snap.toast.is_empty() { snap.toast } else { &hud.notice };
        lines.push(Line::from(""));
        lines.push(Line::from(Span::styled(
            format!(" {msg}"),
            Style::default().fg(Color::Yellow),
        )));
    }

    lines.push(Line::from(""));
    lines.push(Line::from(Span::styled(" ── 快捷键 ──", Style::default().fg(Color::DarkGray))));
    lines.push(Line::from(Span::styled(" F2 手动换段", Style::default().fg(Color::Gray))));
    lines.push(Line::from(Span::styled(" F3 追溯过往会话", Style::default().fg(Color::Gray))));
    lines.push(Line::from(Span::styled(" F4 脱敏开关", Style::default().fg(Color::Gray))));
    lines.push(Line::from(Span::styled(" F5 切双引擎大厅", Style::default().fg(Color::Gray))));
    lines.push(Line::from(Span::styled(" F6 查看段链路", Style::default().fg(Color::Gray))));
    lines.push(Line::from(Span::styled(" F9 折叠右侧栏", Style::default().fg(Color::Gray))));

    f.render_widget(Paragraph::new(lines).wrap(Wrap { trim: false }), rows[0]);

    // Bottom interactive `:` command bar inside sidebar (zero conflict with native `/` commands!)
    let cmd_border_color = if snap.cmd_bar_active { accent } else { Color::Rgb(55, 62, 78) };
    let cmd_text = if snap.cmd_bar_active {
        Line::from(vec![
            Span::styled(" :", Style::default().fg(accent).add_modifier(Modifier::BOLD)),
            Span::styled(snap.cmd_bar_text, Style::default().fg(Color::White)),
        ])
    } else {
        Line::from(Span::styled(" Ctrl+P 侧栏指令", Style::default().fg(Color::DarkGray)))
    };
    let cmd_box = Paragraph::new(cmd_text).block(
        Block::default()
            .borders(Borders::TOP)
            .border_style(Style::default().fg(cmd_border_color)),
    );
    f.render_widget(cmd_box, rows[1]);
}

fn draw_sessions_modal(f: &mut Frame, area: Rect, snap: &UiSnapshot<'_>) {
    let modal_area = centered_rect(76, 68, area);
    f.render_widget(Clear, modal_area);

    let scope = if snap.modal_all_engines { "全部引擎" } else { &snap.hud.engine };
    let title = format!(" 追溯过往会话 [{scope}] · Tab 切范围 · Enter 续接 · d 删除 · Esc 关闭 ");
    let block = Block::default()
        .title(title)
        .borders(Borders::ALL)
        .border_style(Style::default().fg(Color::Cyan));
    let inner = block.inner(modal_area);
    f.render_widget(block, modal_area);

    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Length(2), Constraint::Min(4)])
        .split(inner);

    let filter_line = Paragraph::new(Line::from(vec![
        Span::styled(" 搜索: ", Style::default().fg(Color::Cyan)),
        Span::styled(
            if snap.modal_filter.is_empty() {
                "输入标题 / ID 关键词实时过滤…"
            } else {
                snap.modal_filter
            },
            Style::default().fg(if snap.modal_filter.is_empty() { Color::DarkGray } else { Color::White }),
        ),
    ]));
    f.render_widget(filter_line, chunks[0]);

    let filtered = filtered_sessions(snap);
    let mut items: Vec<ListItem> = Vec::new();
    if filtered.is_empty() {
        items.push(ListItem::new(Line::from(Span::styled(
            "  (无匹配的隔离会话记录)",
            Style::default().fg(Color::DarkGray),
        ))));
    } else {
        for (i, s) in filtered.iter().enumerate() {
            let sel = i == snap.modal_cursor;
            let eng = if s.engine == "claude" { "CC" } else { "CX" };
            let lock = if s.active_elsewhere { " [占用]" } else { "" };
            let line_txt = format!(
                " {} [{}] {}  ·  {}段/{}轮  ({}){}",
                if sel { "▸" } else { " " },
                eng,
                truncate_chars(&s.title, inner.width.saturating_sub(36) as usize),
                s.parts_count,
                s.total_calls,
                short_id(&s.session_id),
                lock,
            );
            let style = if sel {
                Style::default().fg(Color::Black).bg(Color::Cyan).add_modifier(Modifier::BOLD)
            } else {
                Style::default().fg(Color::Gray)
            };
            items.push(ListItem::new(Line::from(Span::styled(line_txt, style))));
        }
    }
    f.render_widget(List::new(items), chunks[1]);
}

fn draw_parts_modal(f: &mut Frame, area: Rect, snap: &UiSnapshot<'_>) {
    let modal_area = centered_rect(64, 56, area);
    f.render_widget(Clear, modal_area);

    let block = Block::default()
        .title(" 多段血缘链路 · Enter 从该段分支继续 · Esc 关闭 ")
        .borders(Borders::ALL)
        .border_style(Style::default().fg(Color::Cyan));
    let inner = block.inner(modal_area);
    f.render_widget(block, modal_area);

    let mut items: Vec<ListItem> = Vec::new();
    if snap.parts_modal_items.is_empty() {
        items.push(ListItem::new(Line::from(Span::styled(
            "  (当前会话尚无多段记录)",
            Style::default().fg(Color::DarkGray),
        ))));
    } else {
        for (i, p) in snap.parts_modal_items.iter().enumerate() {
            let sel = i == snap.modal_cursor;
            let row = format!(
                " {} Part {}  ·  {} 轮  ·  {}  [{}]",
                if sel { "▸" } else { " " },
                p.part_index,
                p.api_calls,
                p.status,
                short_id(&p.thread_id),
            );
            let st = if sel {
                Style::default().fg(Color::Black).bg(Color::Cyan).add_modifier(Modifier::BOLD)
            } else {
                Style::default().fg(Color::Gray)
            };
            items.push(ListItem::new(Line::from(Span::styled(row, st))));
        }
    }
    f.render_widget(List::new(items), inner);
}

pub fn filtered_sessions<'a>(snap: &UiSnapshot<'a>) -> Vec<&'a SessionItem> {
    let q = snap.modal_filter.trim().to_lowercase();
    snap.all_sessions
        .iter()
        .filter(|s| snap.modal_all_engines || s.engine == snap.hud.engine)
        .filter(|s| {
            q.is_empty()
                || s.title.to_lowercase().contains(&q)
                || s.session_id.to_lowercase().contains(&q)
                || s.cwd.to_lowercase().contains(&q)
        })
        .collect()
}

fn gauge_color(pct: usize) -> Color {
    if pct >= 90 {
        Color::Red
    } else if pct >= 70 {
        Color::Yellow
    } else {
        Color::Green
    }
}

fn render_bar(pct: usize, width: usize) -> String {
    let filled = (pct * width) / 100;
    let empty = width.saturating_sub(filled);
    format!("{}{}", "█".repeat(filled), "░".repeat(empty))
}

fn short_id(s: &str) -> String {
    if s.len() <= 10 {
        s.to_string()
    } else {
        format!("…{}", &s[s.len() - 8..])
    }
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    if max_chars <= 2 {
        return String::new();
    }
    let count = s.chars().count();
    if count <= max_chars {
        s.to_string()
    } else {
        let mut out: String = s.chars().take(max_chars - 1).collect();
        out.push('…');
        out
    }
}

fn centered_rect(percent_x: u16, percent_y: u16, r: Rect) -> Rect {
    let vert = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Percentage((100 - percent_y) / 2),
            Constraint::Percentage(percent_y),
            Constraint::Percentage((100 - percent_y) / 2),
        ])
        .split(r);
    Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage((100 - percent_x) / 2),
            Constraint::Percentage(percent_x),
            Constraint::Percentage((100 - percent_x) / 2),
        ])
        .split(vert[1])[1]
}
