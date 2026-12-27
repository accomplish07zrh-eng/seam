#!/usr/bin/env node
/**
 * seam-host-node — Native 60 FPS Windows ConPTY + @xterm/headless split-pane TUI host.
 *
 * Screen 1: Dual-engine split launcher (Left: Codex | Crisp Vertical Divider | Right: Claude Code)
 * Screen 2: Left ~80% 100% Native Official Codex/Claude CLI | Right ~20% Vertical HUD Sidebar
 * Screen 3: Interactive Sessions History & Multi-Part Lineage Overlays + Sidebar `:` Command Bar
 *
 * Communicates with Python WorkspaceSupervisor via `--ipc 127.0.0.1:<port>` JSON-lines.
 */

import net from "node:net";
import pty from "@lydell/node-pty";
import xtermPkg from "@xterm/headless";

const { Terminal } = xtermPkg;

// --- ANSI Style Helpers ---
const RST = "\x1b[0m";
const BOLD = "\x1b[1m";
const DIM = "\x1b[2m";
const FG_CYAN = "\x1b[38;2;92;225;230m";
const FG_CLAUDE = "\x1b[38;2;245;169;127m";
const FG_GREEN = "\x1b[38;2;126;231;135m";
const FG_YELLOW = "\x1b[38;2;242;204;96m";
const FG_RED = "\x1b[38;2;255;123;114m";
const FG_GRAY = "\x1b[38;2;180;188;204m";
const FG_DARK = "\x1b[38;2;108;116;134m";
const FG_BORDER = "\x1b[38;2;64;72;90m";
const FG_WHITE = "\x1b[38;2;240;244;252m";
const BG_SEL_CODEX = "\x1b[48;2;32;96;110m\x1b[38;2;245;252;255m";
const BG_SEL_CLAUDE = "\x1b[48;2;122;74;48m\x1b[38;2;255;248;242m";
const BG_MODAL = "\x1b[48;2;20;24;32m";

function charWidth(cp) {
  if (cp === 0 || cp < 32 || (cp >= 0x7f && cp < 0xa0)) return 0;
  // Combining marks
  if ((cp >= 0x0300 && cp <= 0x036f) || (cp >= 0xfe00 && cp <= 0xfe0f)) return 0;
  // CJK / Fullwidth / Emoji wide ranges
  if (
    cp >= 0x1100 &&
    (cp <= 0x115f ||
      cp === 0x2329 ||
      cp === 0x232a ||
      (cp >= 0x2e80 && cp <= 0xa4cf && cp !== 0x303f) ||
      (cp >= 0xac00 && cp <= 0xd7a3) ||
      (cp >= 0xf900 && cp <= 0xfaff) ||
      (cp >= 0xfe10 && cp <= 0xfe19) ||
      (cp >= 0xfe30 && cp <= 0xfe6f) ||
      (cp >= 0xff00 && cp <= 0xff60) ||
      (cp >= 0xffe0 && cp <= 0xffe6) ||
      (cp >= 0x1f300 && cp <= 0x1faff) ||
      (cp >= 0x20000 && cp <= 0x3fffd))
  ) {
    return 2;
  }
  return 1;
}

function strWidth(s) {
  let w = 0;
  for (const ch of String(s || "")) {
    w += charWidth(ch.codePointAt(0));
  }
  return w;
}

function truncWidth(s, maxW) {
  if (maxW <= 0) return "";
  const str = String(s || "");
  if (strWidth(str) <= maxW) return str;
  let out = "";
  let w = 0;
  const target = Math.max(1, maxW - 1);
  for (const ch of str) {
    const cw = charWidth(ch.codePointAt(0));
    if (w + cw > target) break;
    out += ch;
    w += cw;
  }
  return maxW > 1 ? out + "…" : out;
}

function padWidth(s, targetW) {
  const t = truncWidth(s, targetW);
  const rem = Math.max(0, targetW - strWidth(t));
  return t + " ".repeat(rem);
}

function shortId(s) {
  const str = String(s || "");
  return str.length <= 10 ? str : "…" + str.slice(-8);
}

function renderBar(pct, width) {
  const p = Math.max(0, Math.min(100, pct));
  const filled = Math.round((p * width) / 100);
  return "█".repeat(filled) + "░".repeat(Math.max(0, width - filled));
}

function gaugeColor(pct) {
  if (pct >= 90) return FG_RED;
  if (pct >= 70) return FG_YELLOW;
  return FG_GREEN;
}

// --- Parse CLI Args ---
function parseIpcAddr() {
  const idx = process.argv.indexOf("--ipc");
  if (idx === -1 || !process.argv[idx + 1]) {
    console.error("Usage: node host.mjs --ipc 127.0.0.1:<port>");
    process.exit(2);
  }
  const [host, portStr] = process.argv[idx + 1].split(":");
  return { host: host || "127.0.0.1", port: Number(portStr) };
}

// --- Application State ---
const state = {
  mode: "launcher", // "launcher" | "workspace"
  launcher: {
    cwd: process.cwd(),
    codex: { installed: false, version: "...", model: "...", isolated_dir: "", recent_sessions: [] },
    claude: { installed: false, version: "...", model: "...", isolated_dir: "", recent_sessions: [] },
  },
  selectedSide: 0, // 0 = Codex, 1 = Claude
  leftCursor: 0,
  rightCursor: 0,

  hud: {
    engine: "codex",
    session_id: "",
    title: "新会话",
    part_index: 1,
    stage: "idle",
    api_calls: 0,
    soft_calls: 85,
    input_tokens: 0,
    soft_tokens: 215000,
    cache_pct: null,
    auto_used: 0,
    auto_max: 5,
    dlp_guard: true,
    redacted_hits: 0,
    ws_connected: false,
    parts_chain: [],
    notice: "",
    elapsed_sec: 0,
  },
  showSidebar: true,
  cmdBarActive: false,
  cmdBarText: "",

  modal: "none", // "none" | "sessions" | "parts"
  modalFilter: "",
  modalCursor: 0,
  modalAllEngines: true,
  allSessions: [],
  partsItems: [],

  toast: "",
  toastUntil: 0,

  ptyProc: null,
  xterm: null,
  scrollOffset: 0,
  dirty: true,
  lastClickTime: 0,
  lastClickSide: -1,
};

let ipcSocket = null;
let exiting = false;

function sendEvent(ev) {
  if (ipcSocket && !ipcSocket.destroyed) {
    try {
      ipcSocket.write(JSON.stringify(ev) + "\n");
    } catch {
      // ignore
    }
  }
}

function setToast(text, secs = 5) {
  state.toast = text;
  state.toastUntil = Date.now() + secs * 1000;
  state.dirty = true;
}

function getLayout() {
  const cols = Math.max(40, process.stdout.columns || 120);
  const rows = Math.max(12, process.stdout.rows || 34);
  if (!state.showSidebar || cols < 64) {
    return { cols, rows, leftW: cols, sideW: 0 };
  }
  const sideW = cols >= 130 ? 30 : 26;
  return { cols, rows, leftW: Math.max(30, cols - sideW), sideW };
}

function killPty() {
  if (state.ptyProc) {
    try {
      state.ptyProc.kill();
    } catch {
      // ignore
    }
    state.ptyProc = null;
  }
  if (state.xterm) {
    try {
      state.xterm.dispose();
    } catch {
      // ignore
    }
    state.xterm = null;
  }
  state.scrollOffset = 0;
}

function spawnNativePty(cmd) {
  killPty();
  const { rows, leftW } = getLayout();
  const xterm = new Terminal({
    cols: leftW,
    rows,
    scrollback: 2500,
    allowProposedApi: true,
  });

  try {
    const proc = pty.spawn(cmd.program, cmd.args || [], {
      name: "xterm-256color",
      cols: leftW,
      rows,
      cwd: cmd.cwd || process.cwd(),
      env: cmd.env || process.env,
      useConpty: true,
    });

    state.ptyProc = proc;
    state.xterm = xterm;
    state.scrollOffset = 0;
    state.hud.engine = cmd.engine;
    state.hud.session_id = cmd.session_id;
    state.hud.part_index = cmd.part_index;
    state.mode = "workspace";
    state.modal = "none";
    state.cmdBarActive = false;
    state.dirty = true;

    proc.onData((data) => {
      if (state.xterm === xterm) {
        xterm.write(data, () => {
          state.dirty = true;
        });
      }
    });

    proc.onExit(({ exitCode }) => {
      if (state.ptyProc === proc) {
        state.ptyProc = null;
        state.mode = "launcher";
        sendEvent({ type: "pty_exited", exit_code: exitCode ?? 0 });
        setToast(`原生会话已退出 (exit=${exitCode ?? 0})，已返回双引擎大厅`, 4);
        state.dirty = true;
      }
    });

    if (cmd.initial_input && String(cmd.initial_input).trim()) {
      const txt = String(cmd.initial_input);
      setTimeout(() => {
        if (state.ptyProc === proc) {
          proc.write(txt + "\r");
        }
      }, 1300);
    }
  } catch (err) {
    setToast(`启动原生终端失败: ${err?.message || err}`, 6);
  }
}

function resizePtyToLayout() {
  const { rows, leftW } = getLayout();
  if (state.ptyProc) {
    try {
      state.ptyProc.resize(leftW, rows);
    } catch {
      // ignore
    }
  }
  if (state.xterm) {
    try {
      state.xterm.resize(leftW, rows);
    } catch {
      // ignore
    }
  }
  state.dirty = true;
}

function handleHostCommand(cmd) {
  switch (cmd.type) {
    case "launcher_data": {
      state.launcher = cmd;
      state.leftCursor = Math.min(state.leftCursor, (cmd.codex?.recent_sessions || []).length);
      state.rightCursor = Math.min(state.rightCursor, (cmd.claude?.recent_sessions || []).length);
      state.dirty = true;
      break;
    }
    case "spawn_pty":
      spawnNativePty(cmd);
      break;
    case "send_pty_input":
      if (state.ptyProc && cmd.text) {
        state.ptyProc.write(String(cmd.text));
      }
      break;
    case "hud_update":
      state.hud = cmd;
      state.dirty = true;
      break;
    case "sessions_list":
      state.allSessions = cmd.sessions || [];
      state.modalCursor = 0;
      state.dirty = true;
      break;
    case "parts_list":
      state.partsItems = cmd.parts || [];
      state.modalCursor = 0;
      state.dirty = true;
      break;
    case "toast":
      setToast(cmd.text || "", 5);
      break;
    case "quit":
      cleanupAndExit(0);
      break;
  }
}

// --- xterm Cell-to-ANSI Renderer (TrueColor + 256 + Bold/Dim/Italic/Underline/Inverse + CJK) ---
function cellStyleSeq(cell) {
  const codes = ["0"];
  if (cell.isBold()) codes.push("1");
  if (cell.isDim()) codes.push("2");
  if (cell.isItalic()) codes.push("3");
  if (cell.isUnderline()) codes.push("4");
  if (cell.isInverse()) codes.push("7");

  if (cell.isFgRGB()) {
    const c = cell.getFgColor();
    codes.push(`38;2;${(c >> 16) & 0xff};${(c >> 8) & 0xff};${c & 0xff}`);
  } else if (cell.isFgPalette()) {
    codes.push(`38;5;${cell.getFgColor()}`);
  }
  if (cell.isBgRGB()) {
    const c = cell.getBgColor();
    codes.push(`48;2;${(c >> 16) & 0xff};${(c >> 8) & 0xff};${c & 0xff}`);
  } else if (cell.isBgPalette()) {
    codes.push(`48;5;${cell.getBgColor()}`);
  }
  return `\x1b[${codes.join(";")}m`;
}

function renderXtermRow(buf, y, width, reusableCell) {
  const line = buf.getLine(y);
  if (!line) return RST + " ".repeat(width);
  let out = "";
  let prevStyle = "";
  let col = 0;
  while (col < width) {
    const cell = line.getCell(col, reusableCell);
    if (!cell) {
      if (prevStyle !== RST) {
        out += RST;
        prevStyle = RST;
      }
      out += " ";
      col += 1;
      continue;
    }
    const cw = cell.getWidth();
    if (cw === 0) {
      col += 1;
      continue;
    }
    const st = cellStyleSeq(cell);
    if (st !== prevStyle) {
      out += st;
      prevStyle = st;
    }
    const ch = cell.getChars() || " ";
    if (cw === 2 && col + 1 >= width) {
      out += " ";
      col += 1;
    } else {
      out += ch;
      col += cw;
    }
  }
  return out + RST;
}

// --- Right Vertical HUD Sidebar Lines ---
function buildSidebarRows(rows, sideW) {
  const innerW = Math.max(10, sideW - 1);
  const hud = state.hud;
  const accent = hud.engine === "claude" ? FG_CLAUDE : FG_CYAN;
  const engBadge = hud.engine === "claude" ? "CLAUDE" : "CODEX";
  const barW = Math.max(8, Math.min(20, innerW - 3));
  const callsPct = hud.soft_calls > 0 ? Math.min(100, Math.round((hud.api_calls * 100) / hud.soft_calls)) : 0;
  const tokPct = hud.soft_tokens > 0 ? Math.min(100, Math.round((hud.input_tokens * 100) / hud.soft_tokens)) : 0;

  const lines = [];
  const push = (ansiPrefix, rawText) => {
    lines.push(ansiPrefix + padWidth(rawText, innerW) + RST);
  };
  const pushDual = (leftAnsi, leftTxt, rightAnsi, rightTxt) => {
    const lw = strWidth(leftTxt);
    const availR = Math.max(0, innerW - lw);
    const rt = truncWidth(rightTxt, availR);
    const pad = Math.max(0, innerW - lw - strWidth(rt));
    lines.push(leftAnsi + leftTxt + RST + rightAnsi + rt + RST + " ".repeat(pad));
  };

  pushDual(BOLD + FG_WHITE, " ✦ SEAM · ", BOLD + accent, engBadge);
  push(FG_GRAY, " " + hud.title);
  push(FG_DARK, ` id:${shortId(hud.session_id)} · 独立隔离`);
  push(FG_BORDER, " " + "─".repeat(Math.max(4, innerW - 2)));

  if (hud.stage === "running") {
    pushDual(FG_GREEN, " ● ", FG_WHITE, `运行中 ${hud.elapsed_sec}s`);
  } else if (hud.stage === "rolling") {
    push(FG_YELLOW, " ↻ 无感换段中…");
  } else {
    pushDual(FG_DARK, " ○ ", FG_GRAY, "就绪 · 原生模式");
  }

  pushDual(
    BOLD + accent,
    ` Part ${hud.part_index} `,
    hud.ws_connected ? FG_GREEN : FG_DARK,
    hud.ws_connected ? " ● WS" : " HTTP"
  );
  push("", "");

  pushDual(FG_DARK, " 轮次 ", BOLD + gaugeColor(callsPct), `${hud.api_calls}/${hud.soft_calls}`);
  push(gaugeColor(callsPct), " " + renderBar(callsPct, barW));

  pushDual(
    FG_DARK,
    " 上下文 ",
    BOLD + gaugeColor(tokPct),
    `${Math.floor(hud.input_tokens / 1000)}K/${Math.floor(hud.soft_tokens / 1000)}K`
  );
  push(gaugeColor(tokPct), " " + renderBar(tokPct, barW));

  const cacheStr = hud.cache_pct != null ? `${hud.cache_pct}%` : "--";
  pushDual(FG_DARK, " 缓存 ", FG_GREEN, `${cacheStr}   续接 ${hud.auto_used}/${hud.auto_max}`);
  pushDual(
    FG_DARK,
    " 脱敏 ",
    hud.dlp_guard ? FG_GREEN : FG_YELLOW,
    `${hud.dlp_guard ? "ON" : "OFF"} (洗${hud.redacted_hits})`
  );

  const chain = hud.parts_chain || [];
  if (chain.length > 0) {
    push("", "");
    push(FG_DARK, " ── 段链路 ──");
    for (const p of chain.slice(-4)) {
      const active = p.status === "active";
      push(active ? accent : FG_DARK, ` ${active ? "●" : "✓"} P${p.part_index} · ${p.api_calls}轮`);
    }
  }

  const noticeText = state.toast || hud.notice;
  if (noticeText) {
    push("", "");
    push(FG_YELLOW, " " + noticeText);
  }

  // Reserve bottom lines for shortcuts + `:` command box
  const shortcuts = [
    [FG_DARK, " ── 快捷键 ──"],
    [FG_GRAY, " F2 手动换段"],
    [FG_GRAY, " F3 追溯过往会话"],
    [FG_GRAY, " F4 实时脱敏开关"],
    [FG_GRAY, " F5 返回双引擎大厅"],
    [FG_GRAY, " F6 查看段链路"],
    [FG_GRAY, " F9 折叠右侧栏"],
  ];

  const footerHeight = shortcuts.length + 2;
  const maxBody = Math.max(0, rows - footerHeight);
  const out = lines.slice(0, maxBody);
  while (out.length < maxBody) {
    out.push(" ".repeat(innerW));
  }
  for (const [st, txt] of shortcuts) {
    if (out.length < rows - 2) {
      out.push(st + padWidth(txt, innerW) + RST);
    }
  }

  // Bottom `:` command bar inside right sidebar
  if (out.length < rows - 1) {
    out.push((state.cmdBarActive ? accent : FG_BORDER) + "─".repeat(innerW) + RST);
  }
  if (out.length < rows) {
    if (state.cmdBarActive) {
      out.push(BOLD + accent + " :" + FG_WHITE + padWidth(state.cmdBarText, innerW - 2) + RST);
    } else {
      out.push(FG_DARK + padWidth(" Ctrl+P 侧栏指令", innerW) + RST);
    }
  }
  while (out.length < rows) {
    out.push(" ".repeat(innerW));
  }
  return out;
}

// --- Screen 1: Dual-Engine Split Launcher ---
function renderLauncher(cols, rows) {
  const halfL = Math.floor((cols - 1) / 2);
  const halfR = cols - 1 - halfL;
  const out = [];

  // Header (row 1..2)
  out.push(
    `\x1b[1;1H` +
      BOLD +
      FG_CYAN +
      " ✦ SEAM " +
      RST +
      FG_DARK +
      "· 双引擎完全隔离工作台 · " +
      FG_GRAY +
      padWidth(state.launcher.cwd || "", Math.max(4, cols - 34)) +
      RST
  );
  out.push(`\x1b[2;1H` + FG_BORDER + "─".repeat(cols) + RST);

  const bodyRows = Math.max(6, rows - 4);
  const buildCardLines = (title, hotkey, accent, selBg, info, focused, cursor, w) => {
    const padX = 2;
    const iw = Math.max(10, w - padX * 2);
    const L = [];
    const add = (ansi, txt) => L.push(" ".repeat(padX) + ansi + padWidth(txt, iw) + RST + " ".repeat(padX));

    add("", "");
    add(
      focused ? BOLD + accent : FG_GRAY,
      `${focused ? "▸ " : "  "}${title}   [按 ${hotkey} 速启]`
    );
    add("", "");
    add(
      info.installed ? FG_GREEN : FG_RED,
      `  引擎状态  ${info.installed ? "● " + info.version : "○ 未检测到本机 CLI"}`
    );
    add(FG_WHITE, `  默认模型  ${info.model || "--"}`);
    add(FG_DARK, `  隔离配置  ${info.isolated_dir || "--"}`);
    add("", "");
    add(focused ? accent : FG_BORDER, "─".repeat(iw));

    const newSel = focused && cursor === 0;
    add(
      newSel ? BOLD + selBg : accent,
      newSel ? " ▸ + 新建独立隔离会话 (Enter) " : "   + 新建独立隔离会话"
    );

    const rec = info.recent_sessions || [];
    if (rec.length === 0) {
      add(FG_DARK, "   (暂无独立过往会话，回车直接开启)");
    } else {
      add(FG_DARK, "   ── 过往会话（↑/↓ 选择直接续接）──");
      for (let i = 0; i < Math.min(rec.length, Math.max(1, bodyRows - 12)); i++) {
        const s = rec[i];
        const sel = focused && cursor === i + 1;
        const suffix = ` (${s.parts_count}段·${s.total_calls}轮)`;
        const titleMax = Math.max(6, iw - strWidth(suffix) - 4);
        const rowTxt = ` ${sel ? "▸" : "•"} ${truncWidth(s.title, titleMax)}${suffix}`;
        add(sel ? BOLD + selBg : FG_GRAY, rowTxt);
      }
    }

    while (L.length < bodyRows) {
      L.push(" ".repeat(w));
    }
    return L.slice(0, bodyRows);
  };

  const leftLines = buildCardLines(
    "C O D E X",
    "1",
    FG_CYAN,
    BG_SEL_CODEX,
    state.launcher.codex,
    state.selectedSide === 0,
    state.leftCursor,
    halfL
  );
  const rightLines = buildCardLines(
    "C L A U D E   C O D E",
    "2",
    FG_CLAUDE,
    BG_SEL_CLAUDE,
    state.launcher.claude,
    state.selectedSide === 1,
    state.rightCursor,
    halfR
  );

  for (let i = 0; i < bodyRows; i++) {
    out.push(`\x1b[${i + 3};1H` + leftLines[i] + FG_BORDER + "│" + RST + rightLines[i]);
  }

  // Footer
  out.push(`\x1b[${rows - 1};1H` + FG_BORDER + "─".repeat(cols) + RST);
  const footerMsg = state.toast
    ? FG_YELLOW + padWidth(" " + state.toast, cols) + RST
    : FG_DARK +
      padWidth(
        " ←/→ 或点击切引擎 · ↑/↓ 选新建或过往会话 · Enter 进入原生界面 · 1/2 速启 · F3 全局追溯 · Esc 退出",
        cols
      ) +
      RST;
  out.push(`\x1b[${rows};1H` + footerMsg);
  return out.join("");
}

// --- Overlay Modals (`sessions` & `parts`) ---
function getFilteredSessions() {
  const q = state.modalFilter.trim().toLowerCase();
  return state.allSessions
    .filter((s) => state.modalAllEngines || s.engine === state.hud.engine)
    .filter(
      (s) =>
        !q ||
        (s.title || "").toLowerCase().includes(q) ||
        (s.session_id || "").toLowerCase().includes(q) ||
        (s.cwd || "").toLowerCase().includes(q)
    );
}

function renderModalOverlay(cols, rows) {
  if (state.modal === "none") return "";
  const w = Math.max(44, Math.min(cols - 4, Math.floor(cols * 0.78)));
  const h = Math.max(10, Math.min(rows - 4, Math.floor(rows * 0.68)));
  const x0 = Math.floor((cols - w) / 2) + 1;
  const y0 = Math.floor((rows - h) / 2) + 1;
  const iw = w - 2;
  const buf = [];

  const title =
    state.modal === "sessions"
      ? ` 追溯过往会话 [${state.modalAllEngines ? "全部引擎" : state.hud.engine}] · Tab切范围 · Enter续接 · d删除 · Esc关闭 `
      : ` 多段血缘链路 · Enter 从该段分支继续 · Esc 关闭 `;

  buf.push(`\x1b[${y0};${x0}H` + BG_MODAL + FG_CYAN + "╭" + padWidth(title, iw).replace(/ /g, "─") + "╮" + RST);
  // Actually render clean title inside top border
  const tTrunc = truncWidth(title, Math.max(4, iw - 2));
  const remBar = Math.max(0, iw - strWidth(tTrunc));
  buf[0] = `\x1b[${y0};${x0}H` + BG_MODAL + FG_CYAN + "╭" + BOLD + tTrunc + RST + BG_MODAL + FG_CYAN + "─".repeat(remBar) + "╮" + RST;

  const contentRows = [];
  if (state.modal === "sessions") {
    const fTxt = state.modalFilter ? state.modalFilter : "输入标题 / ID 关键词实时过滤…";
    contentRows.push(
      BG_MODAL + FG_CYAN + " 搜索: " + (state.modalFilter ? FG_WHITE : FG_DARK) + padWidth(fTxt, iw - 7) + RST
    );
    contentRows.push(BG_MODAL + FG_BORDER + "─".repeat(iw) + RST);
    const list = getFilteredSessions();
    state.modalCursor = list.length ? Math.max(0, Math.min(state.modalCursor, list.length - 1)) : 0;
    if (list.length === 0) {
      contentRows.push(BG_MODAL + FG_DARK + padWidth("  (暂无匹配的独立会话记录)", iw) + RST);
    } else {
      const visible = h - 4;
      const start = Math.max(0, state.modalCursor - visible + 1);
      for (let i = start; i < Math.min(list.length, start + visible); i++) {
        const s = list[i];
        const sel = i === state.modalCursor;
        const eng = s.engine === "claude" ? "CC" : "CX";
        const meta = ` · ${s.parts_count}段/${s.total_calls}轮 (${shortId(s.session_id)})`;
        const tMax = Math.max(6, iw - strWidth(meta) - 8);
        const line = ` ${sel ? "▸" : " "} [${eng}] ${truncWidth(s.title, tMax)}${meta}`;
        contentRows.push((sel ? BOLD + BG_SEL_CODEX : BG_MODAL + FG_GRAY) + padWidth(line, iw) + RST);
      }
    }
  } else {
    const list = state.partsItems || [];
    state.modalCursor = list.length ? Math.max(0, Math.min(state.modalCursor, list.length - 1)) : 0;
    if (list.length === 0) {
      contentRows.push(BG_MODAL + FG_DARK + padWidth("  (当前会话尚无多段记录)", iw) + RST);
    } else {
      for (let i = 0; i < Math.min(list.length, h - 2); i++) {
        const p = list[i];
        const sel = i === state.modalCursor;
        const line = ` ${sel ? "▸" : " "} Part ${p.part_index} · ${p.api_calls}轮 · ${p.status} [${shortId(p.thread_id)}]`;
        contentRows.push((sel ? BOLD + BG_SEL_CODEX : BG_MODAL + FG_GRAY) + padWidth(line, iw) + RST);
      }
    }
  }

  for (let r = 0; r < h - 2; r++) {
    const body = contentRows[r] || BG_MODAL + " ".repeat(iw) + RST;
    buf.push(`\x1b[${y0 + 1 + r};${x0}H` + BG_MODAL + FG_CYAN + "│" + RST + body + BG_MODAL + FG_CYAN + "│" + RST);
  }
  buf.push(`\x1b[${y0 + h - 1};${x0}H` + BG_MODAL + FG_CYAN + "╰" + "─".repeat(iw) + "╯" + RST);
  return buf.join("");
}

// --- Master 60 FPS Frame Flush ---
function renderFrame() {
  if (exiting) return;
  if (state.toast && Date.now() >= state.toastUntil) {
    state.toast = "";
    state.dirty = true;
  }
  if (!state.dirty) return;
  state.dirty = false;

  const { cols, rows, leftW, sideW } = getLayout();
  let frame = "\x1b[?2026h\x1b[?25l"; // Synchronized update start + hide cursor

  let cursorSeq = "";
  if (state.mode === "launcher") {
    frame += renderLauncher(cols, rows);
  } else {
    const sideRows = sideW > 0 ? buildSidebarRows(rows, sideW) : null;
    if (state.xterm) {
      const buf = state.xterm.buffer.active;
      const baseY = buf.viewportY;
      const topY = Math.max(0, baseY - state.scrollOffset);
      const cell = buf.getNullCell();
      for (let r = 0; r < rows; r++) {
        const leftStr = renderXtermRow(buf, topY + r, leftW, cell);
        const rightStr = sideRows ? FG_BORDER + "│" + RST + sideRows[r] : "";
        frame += `\x1b[${r + 1};1H` + leftStr + rightStr;
      }
      if (state.modal === "none" && !state.cmdBarActive && state.scrollOffset === 0) {
        const cx = Math.min(leftW, buf.cursorX + 1);
        const cy = Math.min(rows, buf.cursorY + 1);
        cursorSeq = `\x1b[${cy};${cx}H\x1b[?25h`;
      }
    } else {
      for (let r = 0; r < rows; r++) {
        const msg = r === Math.floor(rows / 2) ? FG_DARK + padWidth("  正在启动独立隔离原生终端…", leftW) + RST : " ".repeat(leftW);
        const rightStr = sideRows ? FG_BORDER + "│" + RST + sideRows[r] : "";
        frame += `\x1b[${r + 1};1H` + msg + rightStr;
      }
    }
    if (state.cmdBarActive && state.modal === "none" && sideW > 0) {
      const cx = Math.min(cols, leftW + 4 + strWidth(state.cmdBarText));
      cursorSeq = `\x1b[${rows};${cx}H\x1b[?25h`;
    }
  }

  if (state.modal !== "none") {
    frame += renderModalOverlay(cols, rows);
  }

  frame += cursorSeq + "\x1b[?2026l"; // Synchronized update end
  process.stdout.write(frame);
}

// --- Input Dispatcher (Zero-Translation Forwarding to Native CLI + Hotkey/Mouse Interception) ---
const SGR_MOUSE_RE = /^\x1b\[<(\d+);(\d+);(\d+)([Mm])/;

function submitSidebarCommand(raw) {
  const clean = raw.trim().replace(/^[:/]+/, "");
  if (!clean) return;
  if (clean === "sessions" || clean === "resume" || clean === "switch") {
    state.modal = "sessions";
    state.modalAllEngines = false;
    state.modalFilter = "";
    state.modalCursor = 0;
    sendEvent({ type: "action", name: "open_sessions", arg: null });
  } else if (clean === "parts" || clean === "lineage") {
    state.modal = "parts";
    state.modalCursor = 0;
    sendEvent({ type: "action", name: "open_parts", arg: null });
  } else if (clean === "launcher" || clean === "home") {
    killPty();
    state.mode = "launcher";
    sendEvent({ type: "action", name: "back_launcher", arg: null });
  } else {
    sendEvent({ type: "action", name: "command", arg: clean });
  }
  state.dirty = true;
}

function handleMouse(btn, x, y, kind) {
  const { cols, leftW } = getLayout();
  if (state.modal === "sessions") {
    if (btn === 64) state.modalCursor = Math.max(0, state.modalCursor - 1);
    else if (btn === 65) state.modalCursor += 1;
    state.dirty = true;
    return;
  }
  if (state.mode === "launcher") {
    if (kind === "M" && btn === 0) {
      const side = x <= Math.floor(cols / 2) ? 0 : 1;
      const now = Date.now();
      const isDouble = side === state.lastClickSide && now - state.lastClickTime < 400;
      state.selectedSide = side;
      state.lastClickSide = side;
      state.lastClickTime = now;
      if (isDouble) {
        launchCurrentLauncherSelection();
      }
      state.dirty = true;
    } else if (btn === 64) {
      if (state.selectedSide === 0) state.leftCursor = Math.max(0, state.leftCursor - 1);
      else state.rightCursor = Math.max(0, state.rightCursor - 1);
      state.dirty = true;
    } else if (btn === 65) {
      if (state.selectedSide === 0) {
        state.leftCursor = Math.min((state.launcher.codex?.recent_sessions || []).length, state.leftCursor + 1);
      } else {
        state.rightCursor = Math.min((state.launcher.claude?.recent_sessions || []).length, state.rightCursor + 1);
      }
      state.dirty = true;
    }
    return;
  }

  // Workspace mouse
  if (x <= leftW) {
    if (kind === "M" && btn === 0) {
      state.cmdBarActive = false;
      state.dirty = true;
    } else if (btn === 64) {
      state.scrollOffset = Math.min(2000, state.scrollOffset + 3);
      state.dirty = true;
    } else if (btn === 65) {
      state.scrollOffset = Math.max(0, state.scrollOffset - 3);
      state.dirty = true;
    }
  } else if (kind === "M" && btn === 0) {
    state.cmdBarActive = true;
    state.dirty = true;
  }
}

function launchCurrentLauncherSelection() {
  const isCodex = state.selectedSide === 0;
  const eng = isCodex ? "codex" : "claude";
  const cur = isCodex ? state.leftCursor : state.rightCursor;
  const list = isCodex ? state.launcher.codex?.recent_sessions || [] : state.launcher.claude?.recent_sessions || [];
  const resumeSid = cur > 0 && list[cur - 1] ? list[cur - 1].session_id : null;
  sendEvent({ type: "select_engine", engine: eng, resume_session_id: resumeSid });
}

function handleRawInput(chunkBuf) {
  let s = chunkBuf.toString("utf8");

  // Extract SGR mouse sequences cleanly
  while (s.length > 0) {
    const mm = SGR_MOUSE_RE.exec(s);
    if (mm) {
      handleMouse(Number(mm[1]), Number(mm[2]), Number(mm[3]), mm[4]);
      s = s.slice(mm[0].length);
      continue;
    }

    // Check seam global function keys (Windows Terminal / xterm sequences)
    // F2 = \x1bOQ or \x1b[12~
    // F3 = \x1bOR or \x1b[13~
    // F4 = \x1bOS or \x1b[14~
    // F5 = \x1b[15~
    // F6 = \x1b[17~
    // F9 = \x1b[20~
    const fkeyMatch = /^(?:\x1bO([QRS])|\x1b\[(12|13|14|15|17|20)~)/.exec(s);
    if (fkeyMatch) {
      const code = fkeyMatch[1] || fkeyMatch[2];
      s = s.slice(fkeyMatch[0].length);
      if (state.mode === "workspace" && state.modal === "none") {
        if (code === "Q" || code === "12") sendEvent({ type: "action", name: "new_part", arg: null });
        else if (code === "R" || code === "13") {
          state.modal = "sessions";
          state.modalAllEngines = false;
          state.modalFilter = "";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_sessions", arg: null });
        } else if (code === "S" || code === "14") sendEvent({ type: "action", name: "toggle_dlp", arg: null });
        else if (code === "15") {
          killPty();
          state.mode = "launcher";
          sendEvent({ type: "action", name: "back_launcher", arg: null });
        } else if (code === "17") {
          state.modal = "parts";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_parts", arg: null });
        } else if (code === "20") {
          state.showSidebar = !state.showSidebar;
          resizePtyToLayout();
        }
        state.dirty = true;
        continue;
      } else if (state.mode === "launcher" && (code === "R" || code === "13")) {
        state.modal = "sessions";
        state.modalAllEngines = true;
        state.modalFilter = "";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_sessions", arg: null });
        state.dirty = true;
        continue;
      }
    }

    // Modal input handling
    if (state.modal !== "none") {
      if (s === "\x1b") {
        state.modal = "none";
        state.modalFilter = "";
      } else if (s.startsWith("\x1b[A")) {
        state.modalCursor = Math.max(0, state.modalCursor - 1);
      } else if (s.startsWith("\x1b[B")) {
        state.modalCursor += 1;
      } else if (s === "\t" && state.modal === "sessions") {
        state.modalAllEngines = !state.modalAllEngines;
        state.modalCursor = 0;
      } else if ((s === "\x7f" || s === "\b") && state.modal === "sessions") {
        state.modalFilter = state.modalFilter.slice(0, -1);
        state.modalCursor = 0;
      } else if (s === "\r" || s === "\n") {
        if (state.modal === "sessions") {
          const list = getFilteredSessions();
          const item = list[state.modalCursor];
          if (item) {
            state.modal = "none";
            state.modalFilter = "";
            sendEvent({ type: "action", name: "resume_session", arg: item.session_id });
          }
        } else {
          const p = state.partsItems[state.modalCursor];
          if (p) {
            state.modal = "none";
            sendEvent({ type: "action", name: "resume_part", arg: String(p.part_index) });
          }
        }
      } else if (s === "d" && state.modal === "sessions" && !state.modalFilter) {
        const list = getFilteredSessions();
        const item = list[state.modalCursor];
        if (item) sendEvent({ type: "action", name: "delete_session", arg: item.session_id });
      } else if (state.modal === "sessions" && !s.startsWith("\x1b")) {
        state.modalFilter += s.replace(/[\r\n]/g, "");
        state.modalCursor = 0;
      }
      state.dirty = true;
      return;
    }

    // Screen 1: Launcher input handling
    if (state.mode === "launcher") {
      if (s === "\x1b" || s === "q" || s === "\x03") {
        cleanupAndExit(0);
        return;
      } else if (s.startsWith("\x1b[D") || s === "h") {
        state.selectedSide = 0;
      } else if (s.startsWith("\x1b[C") || s === "l") {
        state.selectedSide = 1;
      } else if (s === "\t") {
        state.selectedSide = 1 - state.selectedSide;
      } else if (s.startsWith("\x1b[A") || s === "k") {
        if (state.selectedSide === 0) state.leftCursor = Math.max(0, state.leftCursor - 1);
        else state.rightCursor = Math.max(0, state.rightCursor - 1);
      } else if (s.startsWith("\x1b[B") || s === "j") {
        if (state.selectedSide === 0) {
          state.leftCursor = Math.min((state.launcher.codex?.recent_sessions || []).length, state.leftCursor + 1);
        } else {
          state.rightCursor = Math.min((state.launcher.claude?.recent_sessions || []).length, state.rightCursor + 1);
        }
      } else if (s === "1") {
        sendEvent({ type: "select_engine", engine: "codex", resume_session_id: null });
      } else if (s === "2") {
        sendEvent({ type: "select_engine", engine: "claude", resume_session_id: null });
      } else if (s === "r") {
        state.modal = "sessions";
        state.modalAllEngines = true;
        state.modalFilter = "";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_sessions", arg: null });
      } else if (s === "\r" || s === "\n") {
        launchCurrentLauncherSelection();
      }
      state.dirty = true;
      return;
    }

    // Screen 2: Workspace — Ctrl+P toggles sidebar `:` command bar
    if (s === "\x10") {
      state.showSidebar = true;
      state.cmdBarActive = !state.cmdBarActive;
      state.cmdBarText = "";
      resizePtyToLayout();
      state.dirty = true;
      return;
    }

    if (state.cmdBarActive) {
      if (s === "\x1b") {
        state.cmdBarActive = false;
        state.cmdBarText = "";
      } else if (s === "\x7f" || s === "\b") {
        state.cmdBarText = state.cmdBarText.slice(0, -1);
      } else if (s === "\r" || s === "\n") {
        const cmd = state.cmdBarText;
        state.cmdBarText = "";
        state.cmdBarActive = false;
        submitSidebarCommand(cmd);
      } else if (!s.startsWith("\x1b")) {
        state.cmdBarText += s.replace(/[\r\n]/g, "");
      }
      state.dirty = true;
      return;
    }

    // Forward ALL remaining raw bytes verbatim straight into native Codex / Claude Code ConPTY!
    if (state.ptyProc) {
      if (state.scrollOffset > 0) {
        state.scrollOffset = 0;
        state.dirty = true;
      }
      state.ptyProc.write(s);
    }
    return;
  }
}

function cleanupAndExit(code = 0) {
  if (exiting) return;
  exiting = true;
  killPty();
  sendEvent({ type: "exit" });
  try {
    if (process.stdin.isTTY) process.stdin.setRawMode(false);
  } catch {
    // ignore
  }
  // Disable SGR mouse, show cursor, leave alternate screen
  process.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l");
  if (ipcSocket) ipcSocket.end();
  process.exit(code);
}

// --- Bootstrap ---
const { host, port } = parseIpcAddr();

ipcSocket = net.createConnection({ host, port }, () => {
  sendEvent({ type: "ready" });
});

let ipcBuf = "";
ipcSocket.on("data", (chunk) => {
  ipcBuf += chunk.toString("utf8");
  let idx;
  while ((idx = ipcBuf.indexOf("\n")) !== -1) {
    const line = ipcBuf.slice(0, idx).trim();
    ipcBuf = ipcBuf.slice(idx + 1);
    if (!line) continue;
    try {
      handleHostCommand(JSON.parse(line));
    } catch {
      // ignore malformed IPC line
    }
  }
});

ipcSocket.on("close", () => cleanupAndExit(0));
ipcSocket.on("error", () => cleanupAndExit(1));

// Enter alternate screen + SGR mouse capture + raw mode
process.stdout.write("\x1b[?1049h\x1b[?1000h\x1b[?1006h\x1b[?25l");
if (process.stdin.isTTY) {
  process.stdin.setRawMode(true);
}
process.stdin.resume();
process.stdin.on("data", handleRawInput);
process.stdout.on("resize", resizePtyToLayout);

const renderTimer = setInterval(renderFrame, 16);
renderTimer.unref();

process.on("SIGINT", () => {
  // Forward Ctrl+C to native CLI when inside workspace, never kill outer host unexpectedly
  if (state.mode === "workspace" && state.ptyProc) {
    state.ptyProc.write("\x03");
  } else {
    cleanupAndExit(0);
  }
});
process.on("SIGTERM", () => cleanupAndExit(0));
