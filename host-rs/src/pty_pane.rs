//! ConPTY child-process manager & virtual terminal screen (`portable-pty` + `vt100`).

use std::collections::HashMap;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use portable_pty::{native_pty_system, Child, CommandBuilder, MasterPty, PtySize};
use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::{Color, Modifier, Style};

pub struct PtyPane {
    master: Box<dyn MasterPty + Send>,
    writer: Box<dyn Write + Send>,
    child: Box<dyn Child + Send + Sync>,
    parser: Arc<Mutex<vt100::Parser>>,
    exited: Arc<AtomicBool>,
    exit_code: Arc<Mutex<Option<i32>>>,
    rows: u16,
    cols: u16,
}

impl PtyPane {
    pub fn spawn(
        program: &str,
        args: &[String],
        cwd: &str,
        env_map: &HashMap<String, String>,
        rows: u16,
        cols: u16,
    ) -> Result<Self, String> {
        let rows = rows.max(4);
        let cols = cols.max(20);
        let pty_system = native_pty_system();
        let pair = pty_system
            .openpty(PtySize {
                rows,
                cols,
                pixel_width: 0,
                pixel_height: 0,
            })
            .map_err(|e| format!("openpty failed: {e}"))?;

        let mut cmd = CommandBuilder::new(program);
        for a in args {
            cmd.arg(a);
        }
        if !cwd.is_empty() {
            cmd.cwd(cwd);
        }
        // Replace environment strictly with isolated env map from seam!
        cmd.env_clear();
        for (k, v) in env_map {
            cmd.env(k, v);
        }

        let child = pair
            .slave
            .spawn_command(cmd)
            .map_err(|e| format!("spawn `{program}` failed: {e}"))?;
        drop(pair.slave);

        let mut reader = pair
            .master
            .try_clone_reader()
            .map_err(|e| format!("clone pty reader failed: {e}"))?;
        let writer = pair
            .master
            .take_writer()
            .map_err(|e| format!("take pty writer failed: {e}"))?;

        let parser = Arc::new(Mutex::new(vt100::Parser::new(rows, cols, 2000)));
        let parser_bg = Arc::clone(&parser);
        let exited = Arc::new(AtomicBool::new(false));
        let exited_bg = Arc::clone(&exited);

        thread::spawn(move || {
            let mut buf = [0u8; 16384];
            loop {
                match reader.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => {
                        if let Ok(mut p) = parser_bg.lock() {
                            p.process(&buf[..n]);
                        }
                    }
                    Err(_) => break,
                }
            }
            exited_bg.store(true, Ordering::SeqCst);
        });

        Ok(Self {
            master: pair.master,
            writer,
            child,
            parser,
            exited,
            exit_code: Arc::new(Mutex::new(None)),
            rows,
            cols,
        })
    }

    pub fn resize(&mut self, rows: u16, cols: u16) {
        let rows = rows.max(4);
        let cols = cols.max(20);
        if rows == self.rows && cols == self.cols {
            return;
        }
        self.rows = rows;
        self.cols = cols;
        let _ = self.master.resize(PtySize {
            rows,
            cols,
            pixel_width: 0,
            pixel_height: 0,
        });
        if let Ok(mut p) = self.parser.lock() {
            p.set_size(rows, cols);
        }
    }

    pub fn write_bytes(&mut self, bytes: &[u8]) {
        let _ = self.writer.write_all(bytes);
        let _ = self.writer.flush();
    }

    pub fn send_key(&mut self, key: KeyEvent) {
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        let alt = key.modifiers.contains(KeyModifiers::ALT);
        let shift = key.modifiers.contains(KeyModifiers::SHIFT);

        let app_cursor = self
            .parser
            .lock()
            .map(|p| p.screen().application_cursor())
            .unwrap_or(false);

        let seq: Vec<u8> = match key.code {
            KeyCode::Char(c) => {
                if ctrl && !alt {
                    let lower = c.to_ascii_lowercase();
                    if lower.is_ascii_lowercase() {
                        vec![(lower as u8) - b'a' + 1]
                    } else if c == '[' {
                        vec![0x1b]
                    } else if c == '\\' {
                        vec![0x1c]
                    } else if c == ']' {
                        vec![0x1d]
                    } else {
                        c.to_string().into_bytes()
                    }
                } else if alt {
                    let mut v = vec![0x1b];
                    v.extend_from_slice(c.to_string().as_bytes());
                    v
                } else {
                    c.to_string().into_bytes()
                }
            }
            KeyCode::Enter => {
                if alt || shift {
                    b"\x1b\r".to_vec()
                } else {
                    b"\r".to_vec()
                }
            }
            KeyCode::Backspace => vec![0x7f],
            KeyCode::Tab => b"\t".to_vec(),
            KeyCode::BackTab => b"\x1b[Z".to_vec(),
            KeyCode::Esc => vec![0x1b],
            KeyCode::Up => if app_cursor { b"\x1bOA" } else { b"\x1b[A" }.to_vec(),
            KeyCode::Down => if app_cursor { b"\x1bOB" } else { b"\x1b[B" }.to_vec(),
            KeyCode::Right => if app_cursor { b"\x1bOC" } else { b"\x1b[C" }.to_vec(),
            KeyCode::Left => if app_cursor { b"\x1bOD" } else { b"\x1b[D" }.to_vec(),
            KeyCode::Home => b"\x1b[H".to_vec(),
            KeyCode::End => b"\x1b[F".to_vec(),
            KeyCode::PageUp => b"\x1b[5~".to_vec(),
            KeyCode::PageDown => b"\x1b[6~".to_vec(),
            KeyCode::Delete => b"\x1b[3~".to_vec(),
            KeyCode::Insert => b"\x1b[2~".to_vec(),
            _ => Vec::new(),
        };
        if !seq.is_empty() {
            // Reset scrollback to live bottom when user types
            if let Ok(mut p) = self.parser.lock() {
                if p.screen().scrollback() > 0 {
                    p.set_scrollback(0);
                }
            }
            self.write_bytes(&seq);
        }
    }

    pub fn scroll_up(&mut self, lines: usize) {
        if let Ok(mut p) = self.parser.lock() {
            let cur = p.screen().scrollback();
            p.set_scrollback(cur.saturating_add(lines));
        }
    }

    pub fn scroll_down(&mut self, lines: usize) {
        if let Ok(mut p) = self.parser.lock() {
            let cur = p.screen().scrollback();
            p.set_scrollback(cur.saturating_sub(lines));
        }
    }

    pub fn poll_exit(&mut self) -> Option<i32> {
        if let Ok(Some(status)) = self.child.try_wait() {
            let code = status.exit_code() as i32;
            if let Ok(mut g) = self.exit_code.lock() {
                *g = Some(code);
            }
            return Some(code);
        }
        if self.exited.load(Ordering::SeqCst) {
            return Some(0);
        }
        None
    }

    pub fn kill(&mut self) {
        let _ = self.child.kill();
    }

    pub fn cursor_position(&self, area: Rect) -> Option<(u16, u16)> {
        let p = self.parser.lock().ok()?;
        let screen = p.screen();
        if screen.hide_cursor() || screen.scrollback() > 0 {
            return None;
        }
        let (r, c) = screen.cursor_position();
        if r < area.height && c < area.width {
            Some((area.x + c, area.y + r))
        } else {
            None
        }
    }

    pub fn render_into(&self, area: Rect, buf: &mut Buffer) {
        let Ok(p) = self.parser.lock() else {
            return;
        };
        let screen = p.screen();
        for row in 0..area.height {
            let mut col: u16 = 0;
            while col < area.width {
                if let Some(cell) = screen.cell(row, col) {
                    if cell.is_wide_continuation() {
                        col += 1;
                        continue;
                    }
                    let mut style = Style::default();
                    if let Some(fg) = convert_color(cell.fgcolor()) {
                        style = style.fg(fg);
                    }
                    if let Some(bg) = convert_color(cell.bgcolor()) {
                        style = style.bg(bg);
                    }
                    let mut mods = Modifier::empty();
                    if cell.bold() {
                        mods |= Modifier::BOLD;
                    }
                    if cell.italic() {
                        mods |= Modifier::ITALIC;
                    }
                    if cell.underline() {
                        mods |= Modifier::UNDERLINED;
                    }
                    if cell.inverse() {
                        mods |= Modifier::REVERSED;
                    }
                    if !mods.is_empty() {
                        style = style.add_modifier(mods);
                    }
                    let contents = cell.contents();
                    let sym = if contents.is_empty() { " " } else { contents };
                    if let Some(dst) = buf.cell_mut((area.x + col, area.y + row)) {
                        dst.set_symbol(sym).set_style(style);
                    }
                    if cell.is_wide() && col + 1 < area.width {
                        if let Some(next_dst) = buf.cell_mut((area.x + col + 1, area.y + row)) {
                            next_dst.set_symbol("").set_style(style);
                        }
                        col += 2;
                        continue;
                    }
                }
                col += 1;
            }
        }
    }
}

fn convert_color(c: vt100::Color) -> Option<Color> {
    match c {
        vt100::Color::Default => None,
        vt100::Color::Idx(i) => Some(Color::Indexed(i)),
        vt100::Color::Rgb(r, g, b) => Some(Color::Rgb(r, g, b)),
    }
}

impl Drop for PtyPane {
    fn drop(&mut self) {
        self.kill();
    }
}
