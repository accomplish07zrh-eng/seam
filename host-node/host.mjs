#!/usr/bin/env node
/**
 * seam-host-node (v0.1.1) — Live Dual-Native Split-Screen Launcher & Clickable Vertical Control Dock.
 *
 * Screen 1 (Dual-Native Split):
 *   Left 50%: REAL official `codex.exe` TUI running live inside ConPTY + @xterm/headless
 *   Divider : Crisp full-height vertical line `│`
 *   Right 50%: REAL official `claude.exe` TUI running live inside ConPTY + @xterm/headless
 *   Clicking either side (or pressing 1/2 or ←/→+Enter) adopts THAT ALREADY-RUNNING native CLI
 *   in-place (zero restart lag!) and unfolds the Right Vertical Control Dock!
 *
 * Screen 2 (Workspace):
 *   Left ~78%: 100% Native Official Codex or Claude Code TUI (zero-translation key forwarding)
 *   Right ~22%: Full Mouse-Clickable Vertical Control Dock:
 *     - Live gauges (calls / context / cache / WS)
 *     - Clickable `[-]` / `[+]` tuners for consecutive auto-rollovers & rollover call threshold
 *     - Clickable toggles for live DLP shield, model, reasoning effort
 *     - Clickable action buttons: [立即换段], [新会话], [切引擎], [清理空]
 *     - Inline scrollable & clickable Past Sessions list (titles + click to switch + `[×]` to delete)
 *     - Collapsible to a 2-col right edge tab `[«]` with 1 click!
 */

import net from "node:net";
import pty from "@lydell/node-pty";
import xtermPkg from "@xterm/headless";

const { Terminal } = xtermPkg;

// --- ANSI Palette ---
const RST = "\x1b[0m";
const BOLD = "\x1b[1m";
const FG_CYAN = "\x1b[38;2;92;225;230m";
const FG_CLAUDE = "\x1b[38;2;245;169;127m";
const FG_GREEN = "\x1b[38;2;126;231;135m";
const FG_YELLOW = "\x1b[38;2;242;204;96m";
const FG_RED = "\x1b[38;2;255;123;114m";
const FG_GRAY = "\x1b[38;2;186;194;210m";
const FG_DARK = "\x1b[38;2;112;120;138m";
const FG_BORDER = "\x1b[38;2;64;72;90m";
const FG_WHITE = "\x1b[38;2;242;246;255m";
const BG_BTN = "\x1b[48;2;36;42;56m";
const BG_BTN_ON = "\x1b[48;2;28;76;56m";
const BG_BTN_OFF = "\x1b[48;2;78;56;28m";
const BG_SEL_CODEX = "\x1b[48;2;30;88;104m\x1b[38;2;245;252;255m";
const BG_SEL_CLAUDE = "\x1b[48;2;116;68;44m\x1b[38;2;255;248;242m";
const BG_MODAL = "\x1b[48;2;18;22;30m";
const BG_TOP_BAR = "\x1b[48;2;22;26;36m";

function charWidth(cp) {
  if (cp === 0 || cp < 32 || (cp >= 0x7f && cp < 0xa0)) return 0;
  if ((cp >= 0x0300 && cp <= 0x036f) || (cp >= 0xfe00 && cp <= 0xfe0f)) return 0;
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
  for (const ch of String(s || "")) w += charWidth(ch.codePointAt(0));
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
  return t + " ".repeat(Math.max(0, targetW - strWidth(t)));
}

function shortId(s) {
  const str = String(s || "");
  return str.length <= 10 ? str : "…" + str.slice(-6);
}

function shortModel(m) {
  const s = String(m || "");
  if (s.includes("astra")) return "astra";
  if (s.includes("sol")) return "sol";
  return truncWidth(s || "model", 8);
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

function parseIpcAddr() {
  const idx = process.argv.indexOf("--ipc");
  if (idx === -1 || !process.argv[idx + 1]) {
    console.error("Usage: node host.mjs --ipc 127.0.0.1:<port>");
    process.exit(2);
  }
  const [host, portStr] = process.argv[idx + 1].split(":");
  return { host: host || "127.0.0.1", port: Number(portStr) };
}

// --- ConPTY + xterm Instance Wrapper ---
function createPtyInstance(spec, cols, rows, onDataDirty, onExitCb) {
  const safeCols = Math.max(20, cols);
  const safeRows = Math.max(6, rows);
  const xterm = new Terminal({
    cols: safeCols,
    rows: safeRows,
    scrollback: 2500,
    allowProposedApi: true,
  });
  const proc = pty.spawn(spec.program, spec.args || [], {
    name: "xterm-256color",
    cols: safeCols,
    rows: safeRows,
    cwd: spec.cwd || process.cwd(),
    env: { ...spec.env, TERM: "xterm-256color", COLORTERM: "truecolor" },
    useConpty: true,
  });
  const inst = { engine: spec.engine, proc, xterm, cols: safeCols, rows: safeRows, alive: true };
  proc.onData((data) => {
    if (inst.alive) {
      xterm.write(data, onDataDirty);
    }
  });
  proc.onExit(({ exitCode }) => {
    inst.alive = false;
    if (onExitCb) onExitCb(inst, exitCode ?? 0);
  });
  return inst;
}

function resizePtyInstance(inst, cols, rows) {
  if (!inst || !inst.alive) return;
  const c = Math.max(20, cols);
  const r = Math.max(6, rows);
  if (c === inst.cols && r === inst.rows) return;
  inst.cols = c;
  inst.rows = r;
  try {
    inst.proc.resize(c, r);
  } catch {
    // ignore
  }
  try {
    inst.xterm.resize(c, r);
  } catch {
    // ignore
  }
}

function disposePtyInstance(inst) {
  if (!inst) return;
  inst.alive = false;
  try {
    inst.proc.kill();
  } catch {
    // ignore
  }
  try {
    inst.xterm.dispose();
  } catch {
    // ignore
  }
}

// --- Application State ---
const state = {
  mode: "launcher", // "launcher" | "workspace"
  cwd: process.cwd(),
  selectedSide: 0, // 0 = Codex, 1 = Claude

  // Live dual-native launcher PTYs (0 API calls!)
  dualCodex: null,
  dualClaude: null,
  dualCodexSpec: null,
  dualClaudeSpec: null,

  // Active workspace PTY
  activePty: null,
  scrollOffset: 0,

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
    auto_enabled: true,
    auto_used: 0,
    auto_max: 5,
    dlp_guard: true,
    redacted_hits: 0,
    ws_connected: false,
    model: "gpt-6.3-astra",
    effort: "xhigh",
    parts_chain: [],
    recent_sessions: [],
    notice: "",
    elapsed_sec: 0,
  },
  showSidebar: true,
  sidebarSessionsScroll: 0,
  cmdBarActive: false,
  cmdBarText: "",
  clickZones: [], // [{ row, x1, x2, onClick }] rebuilt each sidebar render!

  modal: "none", // "none" | "sessions" | "parts"
  modalFilter: "",
  modalCursor: 0,
  modalAllEngines: true,
  allSessions: [],
  partsItems: [],

  toast: "",
  toastUntil: 0,
  dirty: true,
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
  const cols = Math.max(44, process.stdout.columns || 120);
  const rows = Math.max(16, process.stdout.rows || 34);
  if (state.mode === "launcher") {
    const halfL = Math.floor((cols - 1) / 2);
    const halfR = cols - 1 - halfL;
    return { cols, rows, halfL, halfR, bodyRows: Math.max(8, rows - 2), leftW: cols, sideW: 0 };
  }
  if (!state.showSidebar) {
    // Collapsed 3-column right edge tab (`│« `) so user can re-expand with 1 click!
    return { cols, rows, leftW: Math.max(30, cols - 3), sideW: 3, collapsed: true };
  }
  if (cols < 72) {
    return { cols, rows, leftW: cols, sideW: 0, collapsed: false };
  }
  const sideW = cols >= 136 ? 32 : 29;
  return { cols, rows, leftW: Math.max(36, cols - sideW), sideW, collapsed: false };
}

function killAllPtys() {
  disposePtyInstance(state.dualCodex);
  disposePtyInstance(state.dualClaude);
  disposePtyInstance(state.activePty);
  state.dualCodex = null;
  state.dualClaude = null;
  state.activePty = null;
  state.scrollOffset = 0;
}

function startDualNativeLauncher(cmd) {
  killAllPtys();
  state.mode = "launcher";
  state.cwd = cmd.cwd || process.cwd();
  state.dualCodexSpec = cmd.codex || null;
  state.dualClaudeSpec = cmd.claude || null;
  state.allSessions = cmd.recent_sessions || [];
  state.modal = "none";
  state.cmdBarActive = false;

  const { halfL, halfR, bodyRows } = getLayout();
  if (state.dualCodexSpec) {
    try {
      state.dualCodex = createPtyInstance(
        state.dualCodexSpec,
        halfL,
        bodyRows,
        () => { state.dirty = true; },
        null
      );
    } catch (e) {
      setToast(`启动 Codex 预览失败: ${e?.message || e}`, 5);
    }
  }
  if (state.dualClaudeSpec) {
    try {
      state.dualClaude = createPtyInstance(
        state.dualClaudeSpec,
        halfR,
        bodyRows,
        () => { state.dirty = true; },
        null
      );
    } catch (e) {
      setToast(`启动 Claude 预览失败: ${e?.message || e}`, 5);
    }
  }
  state.dirty = true;
}

function adoptDualEngine(engine) {
  const chosen = engine === "claude" ? state.dualClaude : state.dualCodex;
  const other = engine === "claude" ? state.dualCodex : state.dualClaude;
  disposePtyInstance(other);
  state.dualCodex = null;
  state.dualClaude = null;

  if (!chosen || !chosen.alive) {
    // Fallback: ask Python to spawn cleanly
    sendEvent({ type: "select_engine", engine, resume_session_id: null });
    return;
  }

  state.activePty = chosen;
  state.mode = "workspace";
  state.hud.engine = engine;
  state.modal = "none";
  state.cmdBarActive = false;
  state.scrollOffset = 0;

  // Wire workspace exit handler cleanly
  chosen.proc.onExit(({ exitCode }) => {
    if (state.activePty === chosen) {
      state.activePty = null;
      sendEvent({ type: "pty_exited", exit_code: exitCode ?? 0 });
    }
  });

  const { rows, leftW } = getLayout();
  resizePtyInstance(chosen, leftW, rows);
  sendEvent({ type: "adopt_engine", engine });
  state.dirty = true;
}

function spawnWorkspacePty(cmd) {
  killAllPtys();
  state.mode = "workspace";
  state.modal = "none";
  state.cmdBarActive = false;
  state.scrollOffset = 0;

  const { rows, leftW } = getLayout();
  try {
    const inst = createPtyInstance(
      cmd,
      leftW,
      rows,
      () => { state.dirty = true; },
      (exitedInst, code) => {
        if (state.activePty === exitedInst) {
          state.activePty = null;
          sendEvent({ type: "pty_exited", exit_code: code });
        }
      }
    );
    state.activePty = inst;
    state.hud.engine = cmd.engine;
    state.hud.session_id = cmd.session_id;
    state.hud.part_index = cmd.part_index;
    state.dirty = true;

    if (cmd.initial_input && String(cmd.initial_input).trim()) {
      // Prompt-ready detection + Bracketed Paste injection (fallback when CLI positional prompt isn't used)
      const txt = String(cmd.initial_input);
      let waited = 0;
      const pollReady = setInterval(() => {
        waited += 150;
        if (state.activePty !== inst || !inst.alive) {
          clearInterval(pollReady);
          return;
        }
        let screenTxt = "";
        const b = inst.xterm.buffer.active;
        for (let y = 0; y < inst.rows; y++) {
          screenTxt += (b.getLine(b.viewportY + y)?.translateToString(true) || "") + "\n";
        }
        const ready =
          screenTxt.includes("›") ||
          screenTxt.includes("❯") ||
          screenTxt.includes("Ask Codex") ||
          waited >= 10000;
        if (ready) {
          clearInterval(pollReady);
          setTimeout(() => {
            if (state.activePty === inst && inst.alive) {
              inst.proc.write("\x1b[200~" + txt + "\x1b[201~");
              setTimeout(() => {
                if (state.activePty === inst && inst.alive) inst.proc.write("\r");
              }, 250);
            }
          }, 300);
        }
      }, 150);
    }
  } catch (err) {
    setToast(`启动原生终端失败: ${err?.message || err}`, 6);
  }
}

function handleResize() {
  const lay = getLayout();
  if (state.mode === "launcher") {
    resizePtyInstance(state.dualCodex, lay.halfL, lay.bodyRows);
    resizePtyInstance(state.dualClaude, lay.halfR, lay.bodyRows);
  } else if (state.activePty) {
    resizePtyInstance(state.activePty, lay.leftW, lay.rows);
  }
  state.dirty = true;
}

function handleHostCommand(cmd) {
  switch (cmd.type) {
    case "spawn_dual_launcher":
      startDualNativeLauncher(cmd);
      break;
    case "launcher_data":
      // Backwards-compat fallback if launcher_data ever arrives
      state.cwd = cmd.cwd || state.cwd;
      state.dirty = true;
      break;
    case "spawn_pty":
      spawnWorkspacePty(cmd);
      break;
    case "send_pty_input":
      if (state.activePty && state.activePty.alive && cmd.text) {
        state.activePty.proc.write(String(cmd.text));
      }
      break;
    case "hud_update":
      state.hud = cmd;
      if (Array.isArray(cmd.recent_sessions)) {
        state.allSessions = cmd.recent_sessions;
      }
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

// --- xterm Cell-to-ANSI Renderer ---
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

// --- Screen 1: LIVE Dual-Native Split Screen (Left: Real Codex | Vertical Divider | Right: Real Claude Code) ---
function renderDualNativeLauncher(lay) {
  const { cols, rows, halfL, halfR, bodyRows } = lay;
  const out = [];

  // Row 1: Ultra-clean interactive engine header bar
  const codexFocus = state.selectedSide === 0;
  const claudeFocus = state.selectedSide === 1;
  const leftHdr = codexFocus
    ? BOLD + BG_SEL_CODEX + padWidth(" ▸ CODEX（点此或按 1/Enter 进入）", halfL) + RST
    : BG_TOP_BAR + FG_GRAY + padWidth("   CODEX  [点左屏或按 1]", halfL) + RST;
  const rightHdr = claudeFocus
    ? BOLD + BG_SEL_CLAUDE + padWidth(" ▸ CLAUDE CODE（点此或按 2/Enter 进入）", halfR) + RST
    : BG_TOP_BAR + FG_GRAY + padWidth("   CLAUDE CODE  [点右屏或按 2]", halfR) + RST;
  out.push(`\x1b[1;1H` + leftHdr + FG_BORDER + "│" + RST + rightHdr);

  // Rows 2 .. rows-1: REAL LIVE ConPTY screens side by side!
  const cBuf = state.dualCodex ? state.dualCodex.xterm.buffer.active : null;
  const ccBuf = state.dualClaude ? state.dualClaude.xterm.buffer.active : null;
  const cCell = cBuf ? cBuf.getNullCell() : null;
  const ccCell = ccBuf ? ccBuf.getNullCell() : null;
  const cBase = cBuf ? cBuf.viewportY : 0;
  const ccBase = ccBuf ? ccBuf.viewportY : 0;

  for (let r = 0; r < bodyRows; r++) {
    const leftRow = cBuf
      ? renderXtermRow(cBuf, cBase + r, halfL, cCell)
      : FG_DARK + padWidth(r === 2 ? "  正在启动原生 Codex…" : "", halfL) + RST;
    const rightRow = ccBuf
      ? renderXtermRow(ccBuf, ccBase + r, halfR, ccCell)
      : FG_DARK + padWidth(r === 2 ? "  正在启动原生 Claude Code…" : "", halfR) + RST;
    out.push(`\x1b[${r + 2};1H` + leftRow + FG_BORDER + "│" + RST + rightRow);
  }

  // Bottom 1-line calm status bar
  const histCount = state.allSessions.length;
  const footerTxt = state.toast
    ? FG_YELLOW + padWidth(" " + state.toast, cols) + RST
    : BG_TOP_BAR +
      FG_DARK +
      padWidth(
        ` ✦ SEAM 独立隔离 · 直接点击左/右原生界面进入 · ←/→ 切选 · 1/2 速启 · F3 追溯过往会话(${histCount}) · Esc 退出`,
        cols
      ) +
      RST;
  out.push(`\x1b[${rows};1H` + footerTxt);
  return out.join("");
}

// --- Screen 2: Clickable Right Vertical Control Dock ---
function buildClickableSidebar(rows, sideW, leftW) {
  state.clickZones = [];
  const xBase = leftW + 2; // 1-indexed terminal column right after the vertical divider `│`

  // Collapsed 3-col tab mode (`│« `)
  if (sideW <= 3) {
    const out = [];
    for (let r = 0; r < rows; r++) {
      if (r === 0) {
        out.push(BOLD + FG_CYAN + "« " + RST);
        state.clickZones.push({
          row: 1,
          x1: leftW + 1,
          x2: leftW + 3,
          onClick: () => {
            state.showSidebar = true;
            handleResize();
          },
        });
      } else {
        out.push("  ");
      }
    }
    return out;
  }

  const innerW = sideW - 1;
  const hud = state.hud;
  const accent = hud.engine === "claude" ? FG_CLAUDE : FG_CYAN;
  const engBadge = hud.engine === "claude" ? "CLAUDE" : "CODEX";
  const barW = Math.max(8, Math.min(18, innerW - 12));
  const callsPct = hud.soft_calls > 0 ? Math.min(100, Math.round((hud.api_calls * 100) / hud.soft_calls)) : 0;
  const tokPct = hud.soft_tokens > 0 ? Math.min(100, Math.round((hud.input_tokens * 100) / hud.soft_tokens)) : 0;

  const lines = [];
  const addZone = (row1, colOffset, width, onClick) => {
    state.clickZones.push({
      row: row1,
      x1: xBase + colOffset,
      x2: xBase + colOffset + Math.max(1, width) - 1,
      onClick,
    });
  };

  // Helper to compose a row out of clickable/plain segments: [{ text, style, onClick? }]
  const pushRow = (segments) => {
    const row1 = lines.length + 1;
    let rendered = "";
    let col = 0;
    for (const seg of segments) {
      const rem = innerW - col;
      if (rem <= 0) break;
      const t = truncWidth(seg.text, rem);
      const tw = strWidth(t);
      if (seg.onClick && tw > 0) {
        addZone(row1, col, tw, seg.onClick);
      }
      rendered += (seg.style || "") + t + RST;
      col += tw;
    }
    if (col < innerW) rendered += " ".repeat(innerW - col);
    lines.push(rendered);
  };

  const pushSep = () => {
    lines.push(FG_BORDER + "─".repeat(innerW) + RST);
  };

  // Row 1: Brand + Clickable [大厅] & [»] collapse buttons
  const leftTag = ` ✦ ${engBadge}`;
  const rightBtnsW = 11; // " [大厅] [»]"
  const gap1 = Math.max(1, innerW - strWidth(leftTag) - rightBtnsW);
  pushRow([
    { text: leftTag, style: BOLD + accent },
    { text: " ".repeat(gap1) },
    {
      text: "[大厅]",
      style: BG_BTN + FG_GRAY,
      onClick: () => {
        killAllPtys();
        sendEvent({ type: "action", name: "back_launcher", arg: null });
      },
    },
    { text: " " },
    {
      text: "[»]",
      style: BG_BTN + FG_DARK,
      onClick: () => {
        state.showSidebar = false;
        handleResize();
      },
    },
  ]);

  // Row 2: Status + Part + WS
  const stDot = hud.stage === "running" ? "●" : hud.stage === "rolling" ? "↻" : "○";
  const stColor = hud.stage === "running" ? FG_GREEN : hud.stage === "rolling" ? FG_YELLOW : FG_DARK;
  const stText = hud.stage === "running" ? `运行 ${hud.elapsed_sec}s` : hud.stage === "rolling" ? "换段中" : "就绪";
  pushRow([
    { text: ` ${stDot} ${stText}  `, style: stColor },
    { text: `P${hud.part_index}`, style: BOLD + accent },
    { text: hud.ws_connected ? "  ●WS" : "  HTTP", style: hud.ws_connected ? FG_GREEN : FG_DARK },
    { text: hud.cache_pct != null ? `  ${hud.cache_pct}%` : "", style: FG_GREEN },
  ]);

  // Row 3..4: Calls & Context Gauges
  pushRow([
    { text: " 轮次 ", style: FG_DARK },
    { text: padWidth(`${hud.api_calls}/${hud.soft_calls}`, 6), style: BOLD + gaugeColor(callsPct) },
    { text: renderBar(callsPct, barW), style: gaugeColor(callsPct) },
  ]);
  pushRow([
    { text: " 文本 ", style: FG_DARK },
    {
      text: padWidth(`${Math.floor(hud.input_tokens / 1000)}K`, 6),
      style: BOLD + gaugeColor(tokPct),
    },
    { text: renderBar(tokPct, barW), style: gaugeColor(tokPct) },
  ]);
  pushSep();

  // --- Clickable Tuners (Direct Mouse Control!) ---
  pushRow([{ text: " 快捷调节（直接点）", style: FG_DARK }]);

  // Consecutive auto-rollover toggle + tuner [ON] [-] 0/5 [+]
  const autoOn = hud.auto_enabled !== false && hud.auto_max > 0;
  pushRow([
    { text: " 续接 ", style: FG_GRAY },
    {
      text: autoOn ? "ON" : "停",
      style: BOLD + (autoOn ? BG_BTN_ON + FG_GREEN : BG_BTN_OFF + FG_YELLOW),
      onClick: () => sendEvent({ type: "action", name: "toggle_auto", arg: null }),
    },
    { text: " " },
    {
      text: "[-]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_auto", arg: "-1" }),
    },
    { text: ` ${hud.auto_used}/${hud.auto_max} `, style: BOLD + FG_WHITE },
    {
      text: "[+]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_auto", arg: "1" }),
    },
  ]);

  // Rollover calls watermark tuner [-] 85轮 [+]
  pushRow([
    { text: " 轮次水位 ", style: FG_GRAY },
    {
      text: "[-]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_calls", arg: "-5" }),
    },
    { text: ` ${hud.soft_calls}轮 `, style: BOLD + FG_WHITE },
    {
      text: "[+]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_calls", arg: "5" }),
    },
  ]);

  // Rollover context token watermark tuner [-] 215K [+]
  pushRow([
    { text: " 文本水位 ", style: FG_GRAY },
    {
      text: "[-]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_tokens", arg: "-15000" }),
    },
    { text: ` ${Math.floor(hud.soft_tokens / 1000)}K `, style: BOLD + FG_WHITE },
    {
      text: "[+]",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "adjust_tokens", arg: "15000" }),
    },
  ]);

  // Live DLP Redaction Toggle
  pushRow([
    { text: " 实时脱敏 ", style: FG_GRAY },
    {
      text: hud.dlp_guard ? " ● ON  " : " ○ OFF ",
      style: BOLD + (hud.dlp_guard ? BG_BTN_ON + FG_GREEN : BG_BTN_OFF + FG_YELLOW),
      onClick: () => sendEvent({ type: "action", name: "toggle_dlp", arg: null }),
    },
    { text: ` 洗${hud.redacted_hits}处`, style: hud.redacted_hits > 0 ? FG_CYAN : FG_DARK },
  ]);

  // Model & Effort Cyclers
  const modelSegs = [
    { text: " 模型 ", style: FG_GRAY },
    {
      text: `[${shortModel(hud.model)}▾]`,
      style: BG_BTN + FG_WHITE,
      onClick: () => sendEvent({ type: "action", name: "cycle_model", arg: null }),
    },
  ];
  if (hud.engine === "codex") {
    modelSegs.push({ text: " " });
    modelSegs.push({
      text: `[${hud.effort || "xhigh"}▾]`,
      style: BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "cycle_effort", arg: null }),
    });
  }
  pushRow(modelSegs);
  pushSep();

  // --- One-Click Action Buttons ---
  pushRow([
    { text: " " },
    {
      text: " ↻ 立即换段 ",
      style: BOLD + BG_BTN + FG_CYAN,
      onClick: () => sendEvent({ type: "action", name: "new_part", arg: null }),
    },
    { text: " " },
    {
      text: " + 新会话 ",
      style: BOLD + BG_BTN + FG_GREEN,
      onClick: () => sendEvent({ type: "action", name: "new_session", arg: null }),
    },
  ]);
  pushRow([
    { text: " " },
    {
      text: " ⇄ 双引擎 ",
      style: BG_BTN + FG_CLAUDE,
      onClick: () => {
        killAllPtys();
        sendEvent({ type: "action", name: "back_launcher", arg: null });
      },
    },
    { text: " " },
    {
      text: " 段链路 ",
      style: BG_BTN + FG_GRAY,
      onClick: () => {
        state.modal = "parts";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_parts", arg: null });
        state.dirty = true;
      },
    },
    { text: " " },
    {
      text: "清空",
      style: BG_BTN + FG_DARK,
      onClick: () => sendEvent({ type: "action", name: "prune_empty", arg: null }),
    },
  ]);
  pushSep();

  // --- Inline Scrollable & Clickable Past Sessions List (Titles + Switch + Delete!) ---
  const sessions = hud.recent_sessions || state.allSessions || [];
  const hdrTitle = ` 过往会话(${sessions.length})`;
  const hdrGap = Math.max(1, innerW - strWidth(hdrTitle) - 6);
  pushRow([
    { text: hdrTitle, style: FG_DARK },
    { text: " ".repeat(hdrGap) },
    {
      text: "[🔍搜]",
      style: BG_BTN + FG_CYAN,
      onClick: () => {
        state.modal = "sessions";
        state.modalAllEngines = true;
        state.modalFilter = "";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_sessions", arg: null });
        state.dirty = true;
      },
    },
  ]);

  // Reserve bottom 4 rows: notice + lineage pill + sep + command bar
  const reserveBottom = 4;
  const availSessRows = Math.max(1, rows - lines.length - reserveBottom);

  // Current active session header line
  pushRow([
    { text: " ● ", style: accent },
    { text: truncWidth(hud.title || "新会话", innerW - 4), style: BOLD + FG_WHITE },
  ]);

  const otherSessions = sessions.filter((s) => s.session_id !== hud.session_id);
  const listSlots = Math.max(0, availSessRows - 1);
  if (otherSessions.length === 0) {
    if (listSlots > 0) {
      pushRow([{ text: "   (暂无其他历史会话)", style: FG_DARK }]);
    }
  } else {
    state.sidebarSessionsScroll = Math.max(
      0,
      Math.min(state.sidebarSessionsScroll, Math.max(0, otherSessions.length - listSlots))
    );
    const slice = otherSessions.slice(state.sidebarSessionsScroll, state.sidebarSessionsScroll + listSlots);
    for (const s of slice) {
      const badge = s.engine === "claude" ? "CC" : "CX";
      const bColor = s.engine === "claude" ? FG_CLAUDE : FG_CYAN;
      const titleBudget = Math.max(6, innerW - 10);
      const tStr = padWidth(s.title || shortId(s.session_id), titleBudget);
      pushRow([
        { text: " " },
        {
          text: `[${badge}]`,
          style: bColor,
          onClick: () => sendEvent({ type: "action", name: "resume_session", arg: s.session_id }),
        },
        {
          text: " " + tStr,
          style: FG_GRAY,
          onClick: () => sendEvent({ type: "action", name: "resume_session", arg: s.session_id }),
        },
        {
          text: "[×]",
          style: FG_DARK,
          onClick: () => sendEvent({ type: "action", name: "delete_session", arg: s.session_id }),
        },
      ]);
    }
  }

  while (lines.length < rows - reserveBottom) {
    lines.push(" ".repeat(innerW));
  }

  // Notice / Toast line
  const msg = state.toast || hud.notice;
  if (msg) {
    pushRow([{ text: " " + msg, style: FG_YELLOW }]);
  } else {
    const chainStr = (hud.parts_chain || [])
      .slice(-4)
      .map((p) => `${p.status === "active" ? "●" : "✓"}P${p.part_index}`)
      .join(" ");
    pushRow([
      {
        text: " 链路 " + (chainStr || `●P${hud.part_index}`),
        style: FG_DARK,
        onClick: () => {
          state.modal = "parts";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_parts", arg: null });
          state.dirty = true;
        },
      },
    ]);
  }

  // Quick isolation badge
  pushRow([{ text: " 🔒 独立隔离 · 不碰原配置", style: FG_DARK }]);

  // Bottom `:` command bar
  pushSep();
  const cmdRow1 = lines.length + 1;
  addZone(cmdRow1, 0, innerW, () => {
    state.cmdBarActive = true;
    state.dirty = true;
  });
  if (state.cmdBarActive) {
    lines.push(BOLD + accent + " :" + FG_WHITE + padWidth(state.cmdBarText, innerW - 2) + RST);
  } else {
    lines.push(FG_DARK + padWidth(" : 点此 / Ctrl+P 输指令", innerW) + RST);
  }

  while (lines.length < rows) lines.push(" ".repeat(innerW));
  return lines.slice(0, rows);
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
  const w = Math.max(46, Math.min(cols - 4, Math.floor(cols * 0.78)));
  const h = Math.max(10, Math.min(rows - 4, Math.floor(rows * 0.68)));
  const x0 = Math.floor((cols - w) / 2) + 1;
  const y0 = Math.floor((rows - h) / 2) + 1;
  const iw = w - 2;
  const buf = [];

  const title =
    state.modal === "sessions"
      ? ` 追溯过往会话 [${state.modalAllEngines ? "全部引擎" : state.hud.engine}] · Tab切范围 · Enter续接 · d删除 · Esc关闭 `
      : ` 多段血缘链路 · Enter 从该段分支继续 · Esc 关闭 `;
  const tTrunc = truncWidth(title, Math.max(4, iw - 2));
  const remBar = Math.max(0, iw - strWidth(tTrunc));
  buf.push(`\x1b[${y0};${x0}H` + BG_MODAL + FG_CYAN + "╭" + BOLD + tTrunc + RST + BG_MODAL + FG_CYAN + "─".repeat(remBar) + "╮" + RST);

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

  const lay = getLayout();
  let frame = "\x1b[?2026h\x1b[?25l";
  let cursorSeq = "";

  if (state.mode === "launcher") {
    frame += renderDualNativeLauncher(lay);
  } else {
    const { cols, rows, leftW, sideW } = lay;
    const sideRows = sideW > 0 ? buildClickableSidebar(rows, sideW, leftW) : null;
    if (state.activePty) {
      const buf = state.activePty.xterm.buffer.active;
      const topY = Math.max(0, buf.viewportY - state.scrollOffset);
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
    if (state.cmdBarActive && state.modal === "none" && sideW > 3) {
      const cx = Math.min(cols, leftW + 4 + strWidth(state.cmdBarText));
      cursorSeq = `\x1b[${rows};${cx}H\x1b[?25h`;
    }
  }

  if (state.modal !== "none") {
    frame += renderModalOverlay(lay.cols, lay.rows);
  }

  frame += cursorSeq + "\x1b[?2026l";
  process.stdout.write(frame);
}

// --- Input & Hit-Tested Mouse Dispatcher ---
const SGR_MOUSE_RE = /^\x1b\[<(\d+);(\d+);(\d+)([Mm])/;

function submitSidebarCommand(raw) {
  const clean = raw.trim().replace(/^[:/]+/, "");
  if (!clean) return;
  if (clean === "sessions" || clean === "resume" || clean === "switch") {
    state.modal = "sessions";
    state.modalAllEngines = true;
    state.modalFilter = "";
    state.modalCursor = 0;
    sendEvent({ type: "action", name: "open_sessions", arg: null });
  } else if (clean === "parts" || clean === "lineage") {
    state.modal = "parts";
    state.modalCursor = 0;
    sendEvent({ type: "action", name: "open_parts", arg: null });
  } else if (clean === "launcher" || clean === "home") {
    killAllPtys();
    sendEvent({ type: "action", name: "back_launcher", arg: null });
  } else {
    sendEvent({ type: "action", name: "command", arg: clean });
  }
  state.dirty = true;
}

function handleMouse(btn, x, y, kind) {
  const lay = getLayout();

  if (state.modal === "sessions") {
    if (btn === 64) state.modalCursor = Math.max(0, state.modalCursor - 1);
    else if (btn === 65) state.modalCursor += 1;
    state.dirty = true;
    return;
  }

  // Screen 1 (Dual-Native Split): Clicking Left half adopts Codex, Right half adopts Claude Code!
  if (state.mode === "launcher") {
    if (kind === "M" && btn === 0) {
      const engine = x <= lay.halfL ? "codex" : "claude";
      state.selectedSide = engine === "codex" ? 0 : 1;
      adoptDualEngine(engine);
    }
    return;
  }

  // Screen 2 (Workspace): Left pane scroll / focus vs Right Dock clickable hit zones!
  if (x <= lay.leftW) {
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
    return;
  }

  // Right sidebar interactions
  if (btn === 64) {
    state.sidebarSessionsScroll = Math.max(0, state.sidebarSessionsScroll - 1);
    state.dirty = true;
    return;
  }
  if (btn === 65) {
    state.sidebarSessionsScroll += 1;
    state.dirty = true;
    return;
  }
  if (kind === "M" && btn === 0) {
    for (const z of state.clickZones) {
      if (y === z.row && x >= z.x1 && x <= z.x2) {
        z.onClick();
        state.dirty = true;
        return;
      }
    }
  }
}

function handleRawInput(chunkBuf) {
  let s = chunkBuf.toString("utf8");

  while (s.length > 0) {
    const mm = SGR_MOUSE_RE.exec(s);
    if (mm) {
      handleMouse(Number(mm[1]), Number(mm[2]), Number(mm[3]), mm[4]);
      s = s.slice(mm[0].length);
      continue;
    }

    // Global function keys (leaving F2 free for Codex's native warning viewer!)
    // F3 = \x1bOR or \x1b[13~ | F4 = \x1bOS or \x1b[14~ | F5 = \x1b[15~ | F6 = \x1b[17~ | F8 = \x1b[19~ | F9 = \x1b[20~
    const fkeyMatch = /^(?:\x1bO([RS])|\x1b\[(13|14|15|17|19|20)~)/.exec(s);
    if (fkeyMatch) {
      const code = fkeyMatch[1] || fkeyMatch[2];
      s = s.slice(fkeyMatch[0].length);
      if (code === "R" || code === "13") {
        state.modal = "sessions";
        state.modalAllEngines = true;
        state.modalFilter = "";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_sessions", arg: null });
      } else if (state.mode === "workspace" && state.modal === "none") {
        if (code === "S" || code === "14") sendEvent({ type: "action", name: "toggle_dlp", arg: null });
        else if (code === "15") {
          killAllPtys();
          sendEvent({ type: "action", name: "back_launcher", arg: null });
        } else if (code === "17") {
          state.modal = "parts";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_parts", arg: null });
        } else if (code === "19") {
          sendEvent({ type: "action", name: "new_part", arg: null });
        } else if (code === "20") {
          state.showSidebar = !state.showSidebar;
          handleResize();
        }
      }
      state.dirty = true;
      continue;
    }

    // Modal keys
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

    // Screen 1: Dual-Native Split Launcher keys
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
      } else if (s === "1") {
        adoptDualEngine("codex");
      } else if (s === "2") {
        adoptDualEngine("claude");
      } else if (s === "\r" || s === "\n") {
        adoptDualEngine(state.selectedSide === 0 ? "codex" : "claude");
      }
      state.dirty = true;
      return;
    }

    // Screen 2: Workspace — Ctrl+P toggles sidebar `:` bar
    if (s === "\x10") {
      state.showSidebar = true;
      state.cmdBarActive = !state.cmdBarActive;
      state.cmdBarText = "";
      handleResize();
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
    if (state.activePty && state.activePty.alive) {
      if (state.scrollOffset > 0) {
        state.scrollOffset = 0;
        state.dirty = true;
      }
      state.activePty.proc.write(s);
    }
    return;
  }
}

function cleanupAndExit(code = 0) {
  if (exiting) return;
  exiting = true;
  killAllPtys();
  sendEvent({ type: "exit" });
  try {
    if (process.stdin.isTTY) process.stdin.setRawMode(false);
  } catch {
    // ignore
  }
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
      // ignore
    }
  }
});

ipcSocket.on("close", () => cleanupAndExit(0));
ipcSocket.on("error", () => cleanupAndExit(1));

process.stdout.write("\x1b[?1049h\x1b[?1000h\x1b[?1006h\x1b[?25l");
if (process.stdin.isTTY) {
  process.stdin.setRawMode(true);
}
process.stdin.resume();
process.stdin.on("data", handleRawInput);
process.stdout.on("resize", handleResize);

const renderTimer = setInterval(renderFrame, 16);
renderTimer.unref();

process.on("SIGINT", () => {
  if (state.mode === "workspace" && state.activePty && state.activePty.alive) {
    state.activePty.proc.write("\x03");
  } else {
    cleanupAndExit(0);
  }
});
process.on("SIGTERM", () => cleanupAndExit(0));
