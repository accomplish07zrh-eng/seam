//! `seam-host` — Native 60 FPS Windows ConPTY split-pane TUI host for Codex & Claude Code.
//!
//! Connects to Python supervisor over `--ipc 127.0.0.1:<port>` using newline-delimited JSON
//! while owning the console TTY exclusively (zero flicker, full TrueColor, native mouse & keys).

mod pty_pane;
mod ui;

use std::collections::HashMap;
use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;
use std::sync::mpsc::{self, Receiver, Sender};
use std::thread;
use std::time::{Duration, Instant};

use crossterm::event::{
    self, DisableBracketedPaste, DisableMouseCapture, EnableBracketedPaste, EnableMouseCapture,
    Event, KeyCode, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind,
};
use crossterm::execute;
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use ratatui::backend::CrosstermBackend;
use ratatui::Terminal;
use serde::{Deserialize, Serialize};

use crate::pty_pane::PtyPane;
use crate::ui::{
    draw, filtered_sessions, workspace_layout, HudState, LauncherState, ModalMode, PartChainEntry,
    ScreenMode, SessionItem, UiSnapshot,
};

#[derive(Debug, Deserialize)]
#[serde(tag = "type")]
enum HostCommand {
    #[serde(rename = "launcher_data")]
    LauncherData(LauncherState),
    #[serde(rename = "spawn_pty")]
    SpawnPty {
        engine: String,
        session_id: String,
        part_index: usize,
        program: String,
        args: Vec<String>,
        cwd: String,
        env: HashMap<String, String>,
        #[serde(default)]
        initial_input: Option<String>,
    },
    #[serde(rename = "send_pty_input")]
    SendPtyInput { text: String },
    #[serde(rename = "hud_update")]
    HudUpdate(HudState),
    #[serde(rename = "sessions_list")]
    SessionsList { sessions: Vec<SessionItem> },
    #[serde(rename = "parts_list")]
    PartsList { parts: Vec<PartChainEntry> },
    #[serde(rename = "toast")]
    Toast { text: String },
    #[serde(rename = "quit")]
    Quit,
}

#[derive(Debug, Serialize)]
#[serde(tag = "type")]
enum UiEvent {
    #[serde(rename = "ready")]
    Ready,
    #[serde(rename = "select_engine")]
    SelectEngine {
        engine: String,
        resume_session_id: Option<String>,
    },
    #[serde(rename = "action")]
    Action { name: String, arg: Option<String> },
    #[serde(rename = "pty_exited")]
    PtyExited { exit_code: i32 },
    #[serde(rename = "exit")]
    Exit,
}

fn parse_ipc_addr() -> Result<String, String> {
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        if a == "--ipc" {
            return args.next().ok_or_else(|| "missing value for --ipc".to_string());
        }
    }
    Err("Usage: seam-host --ipc 127.0.0.1:<port>".to_string())
}

fn send_event(tx: &mut TcpStream, ev: &UiEvent) {
    if let Ok(line) = serde_json::to_string(ev) {
        let _ = writeln!(tx, "{line}");
        let _ = tx.flush();
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let ipc_addr = parse_ipc_addr()?;
    let mut ipc_tx = TcpStream::connect(&ipc_addr)?;
    let ipc_rx_stream = ipc_tx.try_clone()?;

    let (cmd_tx, cmd_rx): (Sender<HostCommand>, Receiver<HostCommand>) = mpsc::channel();
    thread::spawn(move || {
        let reader = BufReader::new(ipc_rx_stream);
        for line in reader.lines().map_while(Result::ok) {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            if let Ok(cmd) = serde_json::from_str::<HostCommand>(trimmed) {
                if cmd_tx.send(cmd).is_err() {
                    break;
                }
            }
        }
    });

    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(
        stdout,
        EnterAlternateScreen,
        EnableMouseCapture,
        EnableBracketedPaste
    )?;
    let backend = CrosstermBackend::new(stdout);
    let mut terminal = Terminal::new(backend)?;
    terminal.clear()?;

    let run_res = run_event_loop(&mut terminal, &mut ipc_tx, &cmd_rx);

    disable_raw_mode()?;
    execute!(
        terminal.backend_mut(),
        LeaveAlternateScreen,
        DisableMouseCapture,
        DisableBracketedPaste
    )?;
    terminal.show_cursor()?;
    send_event(&mut ipc_tx, &UiEvent::Exit);

    run_res
}

fn run_event_loop(
    terminal: &mut Terminal<CrosstermBackend<io::Stdout>>,
    ipc_tx: &mut TcpStream,
    cmd_rx: &Receiver<HostCommand>,
) -> Result<(), Box<dyn std::error::Error>> {
    let mut mode = ScreenMode::Launcher;
    let mut launcher = LauncherState::default();
    let mut selected_side: usize = 0; // 0 = Codex, 1 = Claude
    let mut left_cursor: usize = 0;
    let mut right_cursor: usize = 0;

    let mut hud = HudState::default();
    let mut show_sidebar = true;
    let mut cmd_bar_active = false;
    let mut cmd_bar_text = String::new();

    let mut modal = ModalMode::None;
    let mut modal_filter = String::new();
    let mut modal_cursor: usize = 0;
    let mut modal_all_engines = true;
    let mut all_sessions: Vec<SessionItem> = Vec::new();
    let mut parts_modal_items: Vec<PartChainEntry> = Vec::new();

    let mut toast = String::new();
    let mut toast_until: Option<Instant> = None;

    let mut pty: Option<PtyPane> = None;
    let mut pending_initial_input: Option<(Instant, String)> = None;

    send_event(ipc_tx, &UiEvent::Ready);

    loop {
        // 1. Drain IPC commands from Python supervisor
        while let Ok(cmd) = cmd_rx.try_recv() {
            match cmd {
                HostCommand::LauncherData(data) => {
                    launcher = data;
                    let left_max = launcher.codex.recent_sessions.len();
                    let right_max = launcher.claude.recent_sessions.len();
                    left_cursor = left_cursor.min(left_max);
                    right_cursor = right_cursor.min(right_max);
                }
                HostCommand::SpawnPty {
                    engine,
                    session_id,
                    part_index,
                    program,
                    args,
                    cwd,
                    env,
                    initial_input,
                } => {
                    if let Some(mut old) = pty.take() {
                        old.kill();
                    }
                    let term_area = terminal.size().map(|s| ratatui::layout::Rect::new(0, 0, s.width, s.height)).unwrap_or_default();
                    let (left_area, _) = workspace_layout(term_area, show_sidebar);
                    match PtyPane::spawn(&program, &args, &cwd, &env, left_area.height, left_area.width) {
                        Ok(pane) => {
                            pty = Some(pane);
                            hud.engine = engine;
                            hud.session_id = session_id;
                            hud.part_index = part_index;
                            mode = ScreenMode::Workspace;
                            modal = ModalMode::None;
                            cmd_bar_active = false;
                            if let Some(init_txt) = initial_input {
                                if !init_txt.trim().is_empty() {
                                    pending_initial_input = Some((Instant::now() + Duration::from_millis(1200), init_txt));
                                }
                            }
                        }
                        Err(e) => {
                            toast = format!("启动原生终端失败: {e}");
                            toast_until = Some(Instant::now() + Duration::from_secs(6));
                        }
                    }
                }
                HostCommand::SendPtyInput { text } => {
                    if let Some(p) = pty.as_mut() {
                        p.write_bytes(text.as_bytes());
                    }
                }
                HostCommand::HudUpdate(next_hud) => {
                    hud = next_hud;
                }
                HostCommand::SessionsList { sessions } => {
                    all_sessions = sessions;
                    modal_cursor = 0;
                }
                HostCommand::PartsList { parts } => {
                    parts_modal_items = parts;
                    modal_cursor = 0;
                }
                HostCommand::Toast { text } => {
                    toast = text;
                    toast_until = Some(Instant::now() + Duration::from_secs(5));
                }
                HostCommand::Quit => return Ok(()),
            }
        }

        if let Some((due, txt)) = pending_initial_input.clone() {
            if Instant::now() >= due {
                if let Some(p) = pty.as_mut() {
                    p.write_bytes(txt.as_bytes());
                    p.write_bytes(b"\r");
                }
                pending_initial_input = None;
            }
        }

        if let Some(exp) = toast_until {
            if Instant::now() >= exp {
                toast.clear();
                toast_until = None;
            }
        }

        // Check if active native CLI exited
        if let Some(p) = pty.as_mut() {
            if let Some(code) = p.poll_exit() {
                pty = None;
                send_event(ipc_tx, &UiEvent::PtyExited { exit_code: code });
                mode = ScreenMode::Launcher;
                toast = format!("原生会话已退出 (exit={code})，已返回双引擎大厅");
                toast_until = Some(Instant::now() + Duration::from_secs(4));
            }
        }

        // 2. Render 60 FPS frame
        let mut cursor_pos: Option<(u16, u16)> = None;
        terminal.draw(|f| {
            let snap = UiSnapshot {
                mode: &mode,
                launcher: &launcher,
                selected_side,
                left_cursor,
                right_cursor,
                hud: &hud,
                show_sidebar,
                cmd_bar_active,
                cmd_bar_text: &cmd_bar_text,
                modal: &modal,
                modal_filter: &modal_filter,
                modal_cursor,
                modal_all_engines,
                all_sessions: &all_sessions,
                parts_modal_items: &parts_modal_items,
                toast: &toast,
                pty: pty.as_ref(),
            };
            cursor_pos = draw(f, &snap);
        })?;
        if let Some((cx, cy)) = cursor_pos {
            terminal.show_cursor()?;
            let _ = execute!(terminal.backend_mut(), crossterm::cursor::MoveTo(cx, cy));
        } else {
            terminal.hide_cursor()?;
        }

        // 3. Poll keyboard / mouse / paste / resize events (16ms tick -> ~60 FPS)
        if !event::poll(Duration::from_millis(16))? {
            continue;
        }
        match event::read()? {
            Event::Resize(cols, rows) => {
                if let Some(p) = pty.as_mut() {
                    let (left_area, _) =
                        workspace_layout(ratatui::layout::Rect::new(0, 0, cols, rows), show_sidebar);
                    p.resize(left_area.height, left_area.width);
                }
            }
            Event::Paste(pasted) => {
                if modal == ModalMode::Sessions {
                    modal_filter.push_str(&pasted);
                    modal_cursor = 0;
                } else if cmd_bar_active {
                    cmd_bar_text.push_str(&pasted);
                } else if mode == ScreenMode::Workspace {
                    if let Some(p) = pty.as_mut() {
                        p.write_bytes(pasted.as_bytes());
                    }
                }
            }
            Event::Mouse(me) => {
                let term_sz = terminal.size()?;
                let term_rect = ratatui::layout::Rect::new(0, 0, term_sz.width, term_sz.height);
                match mode {
                    ScreenMode::Launcher if modal == ModalMode::None => match me.kind {
                        MouseEventKind::Down(MouseButton::Left) => {
                            let half = term_sz.width / 2;
                            selected_side = if me.column < half { 0 } else { 1 };
                        }
                        MouseEventKind::ScrollUp => {
                            if selected_side == 0 {
                                left_cursor = left_cursor.saturating_sub(1);
                            } else {
                                right_cursor = right_cursor.saturating_sub(1);
                            }
                        }
                        MouseEventKind::ScrollDown => {
                            if selected_side == 0 {
                                left_cursor = (left_cursor + 1).min(launcher.codex.recent_sessions.len());
                            } else {
                                right_cursor = (right_cursor + 1).min(launcher.claude.recent_sessions.len());
                            }
                        }
                        _ => {}
                    },
                    _ if modal == ModalMode::Sessions => match me.kind {
                        MouseEventKind::ScrollUp => modal_cursor = modal_cursor.saturating_sub(1),
                        MouseEventKind::ScrollDown => modal_cursor = modal_cursor.saturating_add(1),
                        _ => {}
                    },
                    ScreenMode::Workspace => {
                        let (left_area, _) = workspace_layout(term_rect, show_sidebar);
                        match me.kind {
                            MouseEventKind::ScrollUp if me.column < left_area.width => {
                                if let Some(p) = pty.as_mut() {
                                    p.scroll_up(3);
                                }
                            }
                            MouseEventKind::ScrollDown if me.column < left_area.width => {
                                if let Some(p) = pty.as_mut() {
                                    p.scroll_down(3);
                                }
                            }
                            MouseEventKind::Down(MouseButton::Left) => {
                                if me.column >= left_area.width {
                                    cmd_bar_active = true;
                                } else {
                                    cmd_bar_active = false;
                                }
                            }
                            _ => {}
                        }
                    }
                    _ => {}
                }
            }
            Event::Key(key) if key.kind == KeyEventKind::Press => {
                // Global overlay modal handling
                if modal != ModalMode::None {
                    match key.code {
                        KeyCode::Esc => {
                            modal = ModalMode::None;
                            modal_filter.clear();
                        }
                        KeyCode::Up => modal_cursor = modal_cursor.saturating_sub(1),
                        KeyCode::Down => {
                            let max_len = if modal == ModalMode::Sessions {
                                let snap = UiSnapshot {
                                    mode: &mode, launcher: &launcher, selected_side, left_cursor, right_cursor,
                                    hud: &hud, show_sidebar, cmd_bar_active, cmd_bar_text: &cmd_bar_text,
                                    modal: &modal, modal_filter: &modal_filter, modal_cursor, modal_all_engines,
                                    all_sessions: &all_sessions, parts_modal_items: &parts_modal_items,
                                    toast: &toast, pty: pty.as_ref(),
                                };
                                filtered_sessions(&snap).len()
                            } else {
                                parts_modal_items.len()
                            };
                            if max_len > 0 {
                                modal_cursor = (modal_cursor + 1).min(max_len - 1);
                            }
                        }
                        KeyCode::Tab if modal == ModalMode::Sessions => {
                            modal_all_engines = !modal_all_engines;
                            modal_cursor = 0;
                        }
                        KeyCode::Backspace if modal == ModalMode::Sessions => {
                            modal_filter.pop();
                            modal_cursor = 0;
                        }
                        KeyCode::Char('d') if modal == ModalMode::Sessions && modal_filter.is_empty() => {
                            let snap = UiSnapshot {
                                mode: &mode, launcher: &launcher, selected_side, left_cursor, right_cursor,
                                hud: &hud, show_sidebar, cmd_bar_active, cmd_bar_text: &cmd_bar_text,
                                modal: &modal, modal_filter: &modal_filter, modal_cursor, modal_all_engines,
                                all_sessions: &all_sessions, parts_modal_items: &parts_modal_items,
                                toast: &toast, pty: pty.as_ref(),
                            };
                            if let Some(item) = filtered_sessions(&snap).get(modal_cursor) {
                                send_event(
                                    ipc_tx,
                                    &UiEvent::Action {
                                        name: "delete_session".into(),
                                        arg: Some(item.session_id.clone()),
                                    },
                                );
                            }
                        }
                        KeyCode::Char(c) if modal == ModalMode::Sessions => {
                            modal_filter.push(c);
                            modal_cursor = 0;
                        }
                        KeyCode::Enter => {
                            if modal == ModalMode::Sessions {
                                let snap = UiSnapshot {
                                    mode: &mode, launcher: &launcher, selected_side, left_cursor, right_cursor,
                                    hud: &hud, show_sidebar, cmd_bar_active, cmd_bar_text: &cmd_bar_text,
                                    modal: &modal, modal_filter: &modal_filter, modal_cursor, modal_all_engines,
                                    all_sessions: &all_sessions, parts_modal_items: &parts_modal_items,
                                    toast: &toast, pty: pty.as_ref(),
                                };
                                if let Some(item) = filtered_sessions(&snap).get(modal_cursor) {
                                    let sid = item.session_id.clone();
                                    modal = ModalMode::None;
                                    modal_filter.clear();
                                    send_event(
                                        ipc_tx,
                                        &UiEvent::Action {
                                            name: "resume_session".into(),
                                            arg: Some(sid),
                                        },
                                    );
                                }
                            } else if modal == ModalMode::Parts {
                                if let Some(p_item) = parts_modal_items.get(modal_cursor) {
                                    let idx = p_item.part_index.to_string();
                                    modal = ModalMode::None;
                                    send_event(
                                        ipc_tx,
                                        &UiEvent::Action {
                                            name: "resume_part".into(),
                                            arg: Some(idx),
                                        },
                                    );
                                }
                            }
                        }
                        _ => {}
                    }
                    continue;
                }

                // Screen 1: Dual-Engine Split Launcher keys
                if mode == ScreenMode::Launcher {
                    match key.code {
                        KeyCode::Esc | KeyCode::Char('q') => return Ok(()),
                        KeyCode::Char('c') if key.modifiers.contains(KeyModifiers::CONTROL) => return Ok(()),
                        KeyCode::Left | KeyCode::Char('h') => selected_side = 0,
                        KeyCode::Right | KeyCode::Char('l') => selected_side = 1,
                        KeyCode::Tab => selected_side = 1 - selected_side,
                        KeyCode::Up | KeyCode::Char('k') => {
                            if selected_side == 0 {
                                left_cursor = left_cursor.saturating_sub(1);
                            } else {
                                right_cursor = right_cursor.saturating_sub(1);
                            }
                        }
                        KeyCode::Down | KeyCode::Char('j') => {
                            if selected_side == 0 {
                                left_cursor = (left_cursor + 1).min(launcher.codex.recent_sessions.len());
                            } else {
                                right_cursor = (right_cursor + 1).min(launcher.claude.recent_sessions.len());
                            }
                        }
                        KeyCode::Char('1') => {
                            send_event(
                                ipc_tx,
                                &UiEvent::SelectEngine {
                                    engine: "codex".into(),
                                    resume_session_id: None,
                                },
                            );
                        }
                        KeyCode::Char('2') => {
                            send_event(
                                ipc_tx,
                                &UiEvent::SelectEngine {
                                    engine: "claude".into(),
                                    resume_session_id: None,
                                },
                            );
                        }
                        KeyCode::F(3) | KeyCode::Char('r') => {
                            modal = ModalMode::Sessions;
                            modal_all_engines = true;
                            modal_filter.clear();
                            modal_cursor = 0;
                            send_event(ipc_tx, &UiEvent::Action { name: "open_sessions".into(), arg: None });
                        }
                        KeyCode::Enter => {
                            let (eng, cur, list) = if selected_side == 0 {
                                ("codex", left_cursor, &launcher.codex.recent_sessions)
                            } else {
                                ("claude", right_cursor, &launcher.claude.recent_sessions)
                            };
                            let resume_sid = if cur > 0 {
                                list.get(cur - 1).map(|s| s.session_id.clone())
                            } else {
                                None
                            };
                            send_event(
                                ipc_tx,
                                &UiEvent::SelectEngine {
                                    engine: eng.into(),
                                    resume_session_id: resume_sid,
                                },
                            );
                        }
                        _ => {}
                    }
                    continue;
                }

                // Screen 2: Workspace — seam global hotkeys & sidebar `:` command bar
                if cmd_bar_active {
                    match key.code {
                        KeyCode::Esc => {
                            cmd_bar_active = false;
                            cmd_bar_text.clear();
                        }
                        KeyCode::Backspace => {
                            cmd_bar_text.pop();
                        }
                        KeyCode::Enter => {
                            let raw = cmd_bar_text.trim().to_string();
                            cmd_bar_text.clear();
                            cmd_bar_active = false;
                            if !raw.is_empty() {
                                let clean = raw.trim_start_matches(':').trim_start_matches('/');
                                if clean == "sessions" || clean == "resume" || clean == "switch" {
                                    modal = ModalMode::Sessions;
                                    modal_all_engines = false;
                                    modal_filter.clear();
                                    modal_cursor = 0;
                                    send_event(ipc_tx, &UiEvent::Action { name: "open_sessions".into(), arg: None });
                                } else if clean == "parts" || clean == "lineage" {
                                    modal = ModalMode::Parts;
                                    modal_cursor = 0;
                                    send_event(ipc_tx, &UiEvent::Action { name: "open_parts".into(), arg: None });
                                } else if clean == "launcher" || clean == "home" {
                                    if let Some(mut old) = pty.take() {
                                        old.kill();
                                    }
                                    mode = ScreenMode::Launcher;
                                    send_event(ipc_tx, &UiEvent::Action { name: "back_launcher".into(), arg: None });
                                } else {
                                    send_event(
                                        ipc_tx,
                                        &UiEvent::Action {
                                            name: "command".into(),
                                            arg: Some(clean.to_string()),
                                        },
                                    );
                                }
                            }
                        }
                        KeyCode::Char(c) => cmd_bar_text.push(c),
                        _ => {}
                    }
                    continue;
                }

                match key.code {
                    KeyCode::F(2) => {
                        send_event(ipc_tx, &UiEvent::Action { name: "new_part".into(), arg: None });
                    }
                    KeyCode::F(3) => {
                        modal = ModalMode::Sessions;
                        modal_all_engines = false;
                        modal_filter.clear();
                        modal_cursor = 0;
                        send_event(ipc_tx, &UiEvent::Action { name: "open_sessions".into(), arg: None });
                    }
                    KeyCode::F(4) => {
                        send_event(ipc_tx, &UiEvent::Action { name: "toggle_dlp".into(), arg: None });
                    }
                    KeyCode::F(5) => {
                        if let Some(mut old) = pty.take() {
                            old.kill();
                        }
                        mode = ScreenMode::Launcher;
                        send_event(ipc_tx, &UiEvent::Action { name: "back_launcher".into(), arg: None });
                    }
                    KeyCode::F(6) => {
                        modal = ModalMode::Parts;
                        modal_cursor = 0;
                        send_event(ipc_tx, &UiEvent::Action { name: "open_parts".into(), arg: None });
                    }
                    KeyCode::F(9) => {
                        show_sidebar = !show_sidebar;
                        let sz = terminal.size()?;
                        if let Some(p) = pty.as_mut() {
                            let (left_area, _) = workspace_layout(
                                ratatui::layout::Rect::new(0, 0, sz.width, sz.height),
                                show_sidebar,
                            );
                            p.resize(left_area.height, left_area.width);
                        }
                    }
                    KeyCode::Char('p') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                        show_sidebar = true;
                        cmd_bar_active = true;
                        cmd_bar_text.clear();
                    }
                    _ => {
                        // Forward 100% of native keys directly to the native Codex / Claude Code PTY!
                        if let Some(p) = pty.as_mut() {
                            p.send_key(key);
                        }
                    }
                }
            }
            _ => {}
        }
    }
}
