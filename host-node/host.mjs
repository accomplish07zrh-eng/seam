#!/usr/bin/env node
/**
 * seam-host-node (v0.1.15) — Master-Grade Tri-Native Split Host (Codex + Claude Code + Gemini CLI)
 * & 4-Layer Progressive Vertical Dock.
 *
 * Craft highlights:
 * - Zero-flash double-buffered rollover (`seamless_swap`) + width-safe ANSI scrollback clipping
 *   + guaranteed TCP IPC flush on exit so final scrollback is never dropped.
 * - Live Tri-Native Split Launcher: Codex [1] | Claude Code [2] | Gemini CLI [3] side-by-side.
 * - Optional 1-click/F10 mouse-capture pause (`[复制]`) so users can select/copy native left-pane
 *   text cleanly without holding Shift.
 */

import net from "node:net";
import pty from "@lydell/node-pty";
import xtermPkg from "@xterm/headless";

const { Terminal } = xtermPkg;

// --- Calm Master Palette ---
const RST = "\x1b[0m";
const BOLD = "\x1b[1m";
const FG_CYAN = "\x1b[38;2;92;225;230m";
const FG_CLAUDE = "\x1b[38;2;245;169;127m";
const FG_GEMINI = "\x1b[38;2;130;170;255m";
const FG_GREEN = "\x1b[38;2;126;231;135m";
const FG_YELLOW = "\x1b[38;2;242;204;96m";
const FG_RED = "\x1b[38;2;255;123;114m";
const FG_GRAY = "\x1b[38;2;186;194;210m";
const FG_DARK = "\x1b[38;2;112;120;138m";
const FG_BORDER = "\x1b[38;2;60;68;86m";
const FG_WHITE = "\x1b[38;2;242;246;255m";
const BG_BTN = "\x1b[48;2;36;42;56m";
const BG_BTN_ACCENT = "\x1b[48;2;28;82;96m";
const BG_BTN_ON = "\x1b[48;2;28;74;54m";
const BG_BTN_OFF = "\x1b[48;2;76;56;30m";
const BG_BTN_GOAL = "\x1b[48;2;64;46;104m";
const BG_UNDO = "\x1b[48;2;58;46;24m";
const BG_SEL_CODEX = "\x1b[48;2;30;88;104m\x1b[38;2;245;252;255m";
const BG_SEL_CLAUDE = "\x1b[48;2;116;68;44m\x1b[38;2;255;248;242m";
const BG_SEL_GEMINI = "\x1b[48;2;42;68;126m\x1b[38;2;242;248;255m";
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
  if (s.includes("neon")) return "neon";
  if (s.includes("carbon")) return "carbon";
  if (s.includes("3.1-pro")) return "3.1pro";
  if (s.includes("2.5-pro")) return "2.5pro";
  return truncWidth(s || "model", 8);
}

const ANSI_ESC_RE = /\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;

/** Clip a colored ANSI string safely to `maxW` visible terminal columns without breaking escape sequences. */
function clipAnsiToWidth(ansiStr, maxW) {
  if (maxW <= 0) return RST;
  const src = String(ansiStr || "");
  let out = "";
  let visW = 0;
  let lastIdx = 0;
  ANSI_ESC_RE.lastIndex = 0;

  const appendText = (chunk) => {
    for (const ch of chunk) {
      const cw = charWidth(ch.codePointAt(0));
      if (visW + cw > maxW) return false;
      out += ch;
      visW += cw;
    }
    return true;
  };

  let m;
  let full = false;
  while ((m = ANSI_ESC_RE.exec(src)) !== null) {
    if (m.index > lastIdx) {
      if (!appendText(src.slice(lastIdx, m.index))) {
        full = true;
        break;
      }
    }
    out += m[0];
    lastIdx = ANSI_ESC_RE.lastIndex;
  }
  if (!full && lastIdx < src.length) {
    appendText(src.slice(lastIdx));
  }
  return out + RST + (visW < maxW ? " ".repeat(maxW - visW) : "");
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
    if (inst.alive) xterm.write(data, onDataDirty);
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
  selectedSide: 0,

  dualCodex: null,
  dualClaude: null,
  dualGemini: null,
  dualCodexSpec: null,
  dualClaudeSpec: null,
  dualGeminiSpec: null,
  launcherEngines: ["codex", "claude"],
  mouseCapture: true,

  activePty: null,
  stagingPty: null,
  stagingTimer: null,
  archivedScrollback: [], // Colored ANSI history from prior Parts & restarts!
  scrollOffset: 0,

  hud: {
    engine: "codex",
    session_id: "",
    title: "新会话",
    part_index: 1,
    part_user_turns: 0,
    stage: "idle",
    api_calls: 0,
    soft_calls: 85,
    input_tokens: 0,
    soft_tokens: 215000,
    cache_pct: null,
    auto_enabled: true,
    guard_two_turns: true,
    auto_used: 0,
    auto_max: 5,
    dlp_guard: true,
    redacted_hits: 0,
    ws_connected: false,
    model: "gpt-6.3-astra",
    effort: "xhigh",
    goal_enabled: false,
    pinned_goal: "",
    last_rollover_summary: null,
    undo_deleted: null,
    parts_chain: [],
    recent_sessions: [],
    notice: "",
    elapsed_sec: 0,
  },
  showSidebar: true,
  tunersExpanded: false, // Progressive disclosure: collapsed by default!
  sidebarSessionsScroll: 0,
  cmdBarActive: false,
  cmdBarText: "",
  clickZones: [],

  modal: "none", // "none" | "sessions" | "parts" | "handoff"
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
let lastTypingNotifyMs = 0;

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
    const engines = state.launcherEngines.length ? state.launcherEngines : ["codex", "claude"];
    const n = engines.length;
    const seps = Math.max(0, n - 1);
    const baseW = Math.floor((cols - seps) / n);
    const widths = [];
    let rem = cols - seps;
    for (let i = 0; i < n; i++) {
      const w = i === n - 1 ? rem : baseW;
      widths.push(Math.max(16, w));
      rem -= w;
    }
    return {
      cols,
      rows,
      engines,
      widths,
      halfL: widths[0] || cols,
      halfR: widths[1] || 0,
      bodyRows: Math.max(8, rows - 2),
      leftW: cols,
      sideW: 0,
    };
  }
  if (!state.showSidebar || cols < 76) {
    return { cols, rows, leftW: Math.max(30, cols - 3), sideW: 3, collapsed: true };
  }
  const sideW = cols >= 136 ? 32 : 30;
  return { cols, rows, leftW: Math.max(38, cols - sideW), sideW, collapsed: false };
}

function clearStaging() {
  if (state.stagingTimer) {
    clearInterval(state.stagingTimer);
    state.stagingTimer = null;
  }
  disposePtyInstance(state.stagingPty);
  state.stagingPty = null;
}

function killAllPtys() {
  clearStaging();
  disposePtyInstance(state.dualCodex);
  disposePtyInstance(state.dualClaude);
  disposePtyInstance(state.dualGemini);
  disposePtyInstance(state.activePty);
  state.dualCodex = null;
  state.dualClaude = null;
  state.dualGemini = null;
  state.activePty = null;
  state.scrollOffset = 0;
}

function setMouseCapture(enabled) {
  state.mouseCapture = Boolean(enabled);
  process.stdout.write(state.mouseCapture ? "\x1b[?1000h\x1b[?1006h" : "\x1b[?1006l\x1b[?1000l");
  setToast(
    state.mouseCapture ? "鼠标交互已开启（左屏按住 Shift+拖拽 可复制）" : "纯复制模式已开启（直接拖拽复制 · 按 F10 恢复鼠标点击）",
    4
  );
  state.dirty = true;
}

// --- Seamless Rollover Helpers: Strip Dead Composer Chrome + Suppress Repeated Startup Splash Banners ---
function isTrailingComposerLine(plain) {
  const t = String(plain || "").trim();
  if (!t) return true;
  if (/^[─━═\-╭╮╰╯│┌┐└┘▄▀\s]+$/.test(t)) return true;
  if (/^[>›❯*]\s*[█▉▊▋▌▍▎▏_]?\s*$/.test(t)) return true;
  if (
    t.includes("Ask Codex to do anything") ||
    t.includes("? for shortcuts") ||
    t.includes("for agents") ||
    t.includes("context left") ||
    t.includes("f2 to view") ||
    /^GPT-[\d.]+.*·/.test(t) ||
    t.includes("bypass permissions on") ||
    t.includes("shift+tab to cycle") ||
    t.includes("What should Claude do instead?") ||
    t.includes("esc to interrupt") ||
    t.includes("ctrl+o to expand") ||
    t.includes("Type your message") ||
    t.includes("YOLO mode") ||
    t.includes("YOLO Ctrl+Y") ||
    t.includes("workspace (/directory)") ||
    t.includes("no sandbox") ||
    (/\bsandbox\b/.test(t) && (t.includes("/model") || t.includes("gemini-"))) ||
    t.includes("Request cancelled.") ||
    t.includes("auto-accept") ||
    t.includes("ctrl+c to cancel")
  ) {
    return true;
  }
  return false;
}

function isLeadingSplashLine(plain) {
  const t = String(plain || "").trim();
  if (!t) return true;
  if (/^[─━═\-╭╮╰╯│┌┐└┘\s]+$/.test(t)) return true;
  if (/^[▖▗▘▙▚▛▜▝▞▟█▀▄░▒▓\s]+$/.test(t)) return true;
  if (
    t.includes("Claude Code v") ||
    t.includes("API Usage Billing") ||
    t.includes("OpenAI Codex") ||
    t.includes("permissions:") ||
    t.includes("YOLO mode") ||
    t.includes("Gemini CLI") ||
    t.includes("Authenticated with") ||
    t.includes("Tips for getting started") ||
    t.includes("with max effort") ||
    t.includes("with xhigh effort") ||
    t.includes("with high effort") ||
    /^[>›❯]_?\s*OpenAI Codex/.test(t) ||
    /^[A-Za-z]:\\[^\s]{0,160}$/.test(t) ||
    /^~[\\/][^\s]{0,160}$/.test(t) ||
    /^\/[^\s]{0,160}$/.test(t) ||
    /^gpt-[\d.]+-/.test(t) ||
    /^gemini-[\d.]+-/.test(t)
  ) {
    return true;
  }
  // Claude Code & Gemini CLI ASCII logo lines carry block-art prefix + banner text
  if (/[▖▗▘▙▚▛▜▝▞▟█▀▄]{2,}/.test(t)) return true;
  return false;
}

function detectLeadingBannerRows(inst) {
  if (!inst || !inst.xterm || !inst.isSeamlessContinuation) return 0;
  const buf = inst.xterm.buffer.active;
  const scanMax = Math.min(16, buf.length);
  let sawBanner = false;
  for (let y = 0; y < Math.min(10, scanMax); y++) {
    const t = (buf.getLine(y)?.translateToString(true) || "").trim();
    if (
      t.includes("Claude Code v") ||
      t.includes("OpenAI Codex") ||
      t.includes("permissions:") ||
      t.includes("API Usage Billing") ||
      t.includes("Gemini CLI") ||
      t.includes("Authenticated with") ||
      /[▖▗▘▙▚▛▜▝▞▟█▀▄]{2,}/.test(t)
    ) {
      sawBanner = true;
      break;
    }
  }
  if (!sawBanner) return inst.skipTopRows || 0;
  let skip = 0;
  for (let y = 0; y < scanMax; y++) {
    const t = (buf.getLine(y)?.translateToString(true) || "").trim();
    if (isLeadingSplashLine(t)) {
      skip = y + 1;
    } else {
      break;
    }
  }
  const cursorAbs = buf.viewportY + buf.cursorY;
  return Math.max(0, Math.min(skip, cursorAbs));
}

// --- Snapshot Colored ANSI Lines from an Active xterm for Cross-Part Scrollback Continuity ---
function snapshotXtermAnsiLines(inst, maxLines = 180, stripComposer = false) {
  if (!inst || !inst.xterm) return [];
  const buf = inst.xterm.buffer.active;
  const total = buf.length;
  const cell = buf.getNullCell();
  const out = [];
  const minRow = inst.isSeamlessContinuation ? detectLeadingBannerRows(inst) : 0;
  const start = Math.max(minRow, total - maxLines);
  for (let y = start; y < total; y++) {
    const line = buf.getLine(y);
    if (!line) continue;
    const plain = line.translateToString(true);
    out.push({ plain, ansi: renderXtermRow(buf, y, inst.cols, cell) });
  }
  while (out.length > 0 && !out[out.length - 1].plain.trim()) {
    out.pop();
  }
  if (stripComposer) {
    // Codex 0.180 footer wraps long session titles between `GPT-... · ...` and `← for agents · ? for shortcuts`;
    // strip that whole wrapped footer block first so the dead input box above it is cleanly removed!
    const tailLen = out.length;
    if (tailLen >= 2) {
      const lastPlain = out[tailLen - 1].plain.trim();
      if (lastPlain.includes("for agents") || lastPlain.includes("f2 to view") || lastPlain.includes("? for shortcuts")) {
        for (let back = 1; back <= Math.min(5, tailLen - 1); back++) {
          const p = out[tailLen - 1 - back].plain.trim();
          if (/^GPT-[\d.]+.*·/.test(p)) {
            out.length = tailLen - 1 - back;
            break;
          }
        }
      }
    }
    let trimmed = 0;
    while (out.length > 0 && trimmed < 16 && isTrailingComposerLine(out[out.length - 1].plain)) {
      out.pop();
      trimmed += 1;
    }
  }
  return out.map((x) => x.ansi);
}

function buildDividerAnsiLine(label, width) {
  const txt = ` · ${label || "上下文已刷新"} · `;
  const tw = strWidth(txt);
  const side = Math.max(2, Math.floor((Math.max(10, width) - tw) / 2));
  const right = Math.max(2, Math.max(10, width) - tw - side);
  return FG_BORDER + "─".repeat(side) + FG_DARK + txt + FG_BORDER + "─".repeat(right) + RST;
}

function archiveActiveScreen(dividerLabel) {
  if (!state.activePty) return;
  const isRollover = Boolean(dividerLabel);
  const snapped = snapshotXtermAnsiLines(state.activePty, 180, isRollover);
  if (snapped.length === 0) return;
  if (dividerLabel) {
    snapped.push(buildDividerAnsiLine(dividerLabel, state.activePty.cols));
  }
  state.archivedScrollback = state.archivedScrollback.concat(snapped).slice(-600);
  sendEvent({ type: "save_scrollback", lines: snapped });
}

function getLauncherPty(engine) {
  if (engine === "claude") return state.dualClaude;
  if (engine === "gemini") return state.dualGemini;
  return state.dualCodex;
}

function setLauncherPty(engine, inst) {
  if (engine === "claude") state.dualClaude = inst;
  else if (engine === "gemini") state.dualGemini = inst;
  else state.dualCodex = inst;
}

function startDualNativeLauncher(cmd) {
  if (state.activePty) archiveActiveScreen("");
  killAllPtys();
  state.archivedScrollback = [];
  state.mode = "launcher";
  state.cwd = cmd.cwd || process.cwd();
  state.dualCodexSpec = cmd.codex || null;
  state.dualClaudeSpec = cmd.claude || null;
  state.dualGeminiSpec = cmd.gemini || null;
  const engines = [];
  if (state.dualCodexSpec) engines.push("codex");
  if (state.dualClaudeSpec) engines.push("claude");
  if (state.dualGeminiSpec) engines.push("gemini");
  state.launcherEngines = engines.length ? engines : ["codex", "claude"];
  state.selectedSide = Math.min(state.selectedSide, state.launcherEngines.length - 1);
  state.allSessions = cmd.recent_sessions || [];
  state.modal = "none";
  state.cmdBarActive = false;

  const lay = getLayout();
  const specs = {
    codex: state.dualCodexSpec,
    claude: state.dualClaudeSpec,
    gemini: state.dualGeminiSpec,
  };
  lay.engines.forEach((eng, idx) => {
    const sp = specs[eng];
    if (!sp) return;
    try {
      const inst = createPtyInstance(
        sp,
        lay.widths[idx],
        lay.bodyRows,
        () => { state.dirty = true; },
        null
      );
      setLauncherPty(eng, inst);
    } catch (e) {
      setToast(`启动 ${eng.toUpperCase()} 失败: ${e?.message || e}`, 5);
    }
  });
  state.dirty = true;
}

function adoptDualEngine(engine) {
  const chosen = getLauncherPty(engine);
  for (const eng of ["codex", "claude", "gemini"]) {
    if (eng !== engine) {
      disposePtyInstance(getLauncherPty(eng));
      setLauncherPty(eng, null);
    }
  }
  state.dualCodex = null;
  state.dualClaude = null;
  state.dualGemini = null;

  if (!chosen || !chosen.alive) {
    sendEvent({ type: "select_engine", engine, resume_session_id: null });
    return;
  }

  state.activePty = chosen;
  state.mode = "workspace";
  state.hud.engine = engine;
  state.modal = "none";
  state.cmdBarActive = false;
  state.scrollOffset = 0;

  wireWorkspaceExit(chosen);

  const { rows, leftW } = getLayout();
  resizePtyInstance(chosen, leftW, rows);
  sendEvent({ type: "adopt_engine", engine });
  state.dirty = true;
}

function wireWorkspaceExit(inst) {
  inst.proc.onExit(({ exitCode }) => {
    if (state.activePty === inst) {
      archiveActiveScreen("");
      state.activePty = null;
      sendEvent({ type: "pty_exited", exit_code: exitCode ?? 0 });
    }
  });
}

function spawnWorkspacePty(cmd) {
  const { rows, leftW } = getLayout();

  // Zero-Flash Double-Buffered Rollover! Keep old Part visible until Part N+1 renders real output!
  if (cmd.seamless_swap && state.activePty && state.activePty.alive) {
    clearStaging();
    try {
      const staged = createPtyInstance(
        cmd,
        leftW,
        rows,
        () => {
          // Only mark dirty once promoted
          if (state.activePty === staged) state.dirty = true;
        },
        null
      );
      state.stagingPty = staged;
      let elapsed = 0;
      const finishSwap = () => {
        if (state.stagingTimer) {
          clearInterval(state.stagingTimer);
          state.stagingTimer = null;
        }
        if (state.stagingPty !== staged) return;
        state.stagingPty = null;
        staged.isSeamlessContinuation = true;
        staged.skipTopRows = detectLeadingBannerRows(staged);
        archiveActiveScreen(cmd.divider_label || `Part ${cmd.part_index}`);
        const old = state.activePty;
        state.activePty = staged;
        wireWorkspaceExit(staged);
        disposePtyInstance(old);
        state.hud.engine = cmd.engine;
        state.hud.session_id = cmd.session_id;
        state.hud.part_index = cmd.part_index;
        state.scrollOffset = 0;
        state.dirty = true;
      };

      state.stagingTimer = setInterval(() => {
        elapsed += 120;
        if (!staged.alive) {
          finishSwap();
          return;
        }
        const b = staged.xterm.buffer.active;
        let nonEmpty = 0;
        let hasPostBannerContent = false;
        let hasPrompt = false;
        for (let y = 0; y < staged.rows; y++) {
          const t = (b.getLine(b.viewportY + y)?.translateToString(true) || "").trim();
          if (t) {
            nonEmpty += 1;
            if (!isLeadingSplashLine(t)) hasPostBannerContent = true;
            if (
              t.includes("›") ||
              t.includes("❯") ||
              t.includes("OpenAI Codex") ||
              t.includes("Claude Code") ||
              t.includes("Gemini CLI") ||
              t.includes("Type your message") ||
              t.includes("YOLO")
            ) {
              hasPrompt = true;
            }
          }
        }
        const maxWait = cmd.engine === "gemini" ? 7500 : 4500;
        if ((hasPostBannerContent && elapsed >= 700) || (hasPrompt && nonEmpty >= 3 && elapsed >= 1500) || elapsed >= maxWait) {
          finishSwap();
        }
      }, 120);
      return;
    } catch (err) {
      setToast(`后台预热新段失败: ${err?.message || err}`, 6);
    }
  }

  // Standard direct workspace spawn (session switch / resume / new session)
  killAllPtys();
  state.mode = "workspace";
  state.modal = "none";
  state.cmdBarActive = false;
  state.scrollOffset = 0;

  try {
    const inst = createPtyInstance(
      cmd,
      leftW,
      rows,
      () => { state.dirty = true; },
      (exitedInst, code) => {
        if (state.activePty === exitedInst) {
          archiveActiveScreen("");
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
  } catch (err) {
    setToast(`启动原生终端失败: ${err?.message || err}`, 6);
  }
}

function handleResize() {
  const lay = getLayout();
  if (state.mode === "launcher") {
    lay.engines.forEach((eng, idx) => {
      resizePtyInstance(getLauncherPty(eng), lay.widths[idx], lay.bodyRows);
    });
  } else {
    resizePtyInstance(state.activePty, lay.leftW, lay.rows);
    resizePtyInstance(state.stagingPty, lay.leftW, lay.rows);
  }
  state.dirty = true;
}

function handleHostCommand(cmd) {
  switch (cmd.type) {
    case "spawn_dual_launcher":
      startDualNativeLauncher(cmd);
      break;
    case "load_scrollback":
      state.archivedScrollback = Array.isArray(cmd.lines) ? cmd.lines.slice(-600) : [];
      state.scrollOffset = 0;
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
    case "submit_pty_prompt":
      if (state.activePty && state.activePty.alive && cmd.text) {
        const inst = state.activePty;
        const singleLine = String(cmd.text).replace(/\r?\n+/g, " ").trim();
        inst.proc.write("\x1b[200~" + singleLine + "\x1b[201~");
        setTimeout(() => {
          if (state.activePty === inst && inst.alive) inst.proc.write("\r");
        }, 350);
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

// --- Screen 1: LIVE Tri-Native Split Screen (Codex | Claude Code | Gemini CLI) ---
function renderDualNativeLauncher(lay) {
  const { cols, rows, engines, widths, bodyRows } = lay;
  const out = [];
  const metaMap = {
    codex: { label: "CODEX", key: "1", selBg: BG_SEL_CODEX },
    claude: { label: "CLAUDE CODE", key: "2", selBg: BG_SEL_CLAUDE },
    gemini: { label: "GEMINI CLI", key: "3", selBg: BG_SEL_GEMINI },
  };

  let hdrLine = "";
  const bufs = [];
  const cells = [];
  const bases = [];
  engines.forEach((eng, i) => {
    const w = widths[i];
    const m = metaMap[eng] || { label: eng.toUpperCase(), key: String(i + 1), selBg: BG_SEL_CODEX };
    const focus = state.selectedSide === i;
    const hdr = focus
      ? BOLD + m.selBg + padWidth(` ▸ ${m.label}（点击或按 ${m.key}/Enter）`, w) + RST
      : BG_TOP_BAR + FG_GRAY + padWidth(`   ${m.label}  [按 ${m.key}]`, w) + RST;
    if (i > 0) hdrLine += FG_BORDER + "│" + RST;
    hdrLine += hdr;
    const inst = getLauncherPty(eng);
    const b = inst ? inst.xterm.buffer.active : null;
    bufs.push(b);
    cells.push(b ? b.getNullCell() : null);
    bases.push(b ? b.viewportY : 0);
  });
  out.push(`\x1b[1;1H` + hdrLine);

  for (let r = 0; r < bodyRows; r++) {
    let rowStr = "";
    engines.forEach((eng, i) => {
      if (i > 0) rowStr += FG_BORDER + "│" + RST;
      const b = bufs[i];
      const w = widths[i];
      rowStr += b
        ? renderXtermRow(b, bases[i] + r, w, cells[i])
        : FG_DARK + padWidth(r === 2 ? `  正在启动原生 ${eng.toUpperCase()}…` : "", w) + RST;
    });
    out.push(`\x1b[${r + 2};1H` + rowStr);
  }

  const histCount = state.allSessions.length;
  const keyHint = engines.length >= 3 ? "1/2/3" : "1/2";
  const footerTxt = state.toast
    ? FG_YELLOW + padWidth(" " + state.toast, cols) + RST
    : BG_TOP_BAR +
      FG_DARK +
      padWidth(
        ` ✦ SEAM 100% 独立隔离 · 点击任一原生界面进入 · ←/→ 切选 · ${keyHint} 速启 · F3 追溯过往会话(${histCount}) · Esc 退出`,
        cols
      ) +
      RST;
  out.push(`\x1b[${rows};1H` + footerTxt);
  return out.join("");
}

// --- Screen 2: Master-Grade 4-Layer Progressive-Disclosure Right Vertical Dock ---
function buildClickableSidebar(rows, sideW, leftW) {
  state.clickZones = [];
  const xBase = leftW + 2;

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
  const accent = hud.engine === "claude" ? FG_CLAUDE : hud.engine === "gemini" ? FG_GEMINI : FG_CYAN;
  const engBadge = hud.engine === "claude" ? "CLAUDE" : hud.engine === "gemini" ? "GEMINI" : "CODEX";
  const barW = Math.max(8, Math.min(18, innerW - 12));
  const callsPct = hud.soft_calls > 0 ? Math.min(100, Math.round((hud.api_calls * 100) / hud.soft_calls)) : 0;
  const tokPct = hud.soft_tokens > 0 ? Math.min(100, Math.round((hud.input_tokens * 100) / hud.soft_tokens)) : 0;
  const nearRollover = Math.max(callsPct, tokPct) >= 85;

  const lines = [];
  const addZone = (row1, colOffset, width, onClick) => {
    state.clickZones.push({
      row: row1,
      x1: xBase + colOffset,
      x2: xBase + colOffset + Math.max(1, width) - 1,
      onClick,
    });
  };

  const pushRow = (segments) => {
    const row1 = lines.length + 1;
    let rendered = "";
    let col = 0;
    for (const seg of segments) {
      const rem = innerW - col;
      if (rem <= 0) break;
      const t = truncWidth(seg.text, rem);
      const tw = strWidth(t);
      if (seg.onClick && tw > 0) addZone(row1, col, tw, seg.onClick);
      rendered += (seg.style || "") + t + RST;
      col += tw;
    }
    if (col < innerW) rendered += " ".repeat(innerW - col);
    lines.push(rendered);
  };

  const pushSep = () => {
    lines.push(FG_BORDER + "─".repeat(innerW) + RST);
  };

  // === TOP BAR: Engine · Part · WS   [大厅] [»] ===
  const brandLeft = ` ✦ ${engBadge}·P${hud.part_index}`;
  const wsSpan = hud.ws_connected ? "·WS" : "";
  const rightBtnsW = 11;
  const gapTop = Math.max(1, innerW - strWidth(brandLeft + wsSpan) - rightBtnsW);
  pushRow([
    { text: brandLeft, style: BOLD + accent },
    { text: wsSpan, style: FG_GREEN },
    { text: " ".repeat(gapTop) },
    {
      text: "[大厅]",
      style: BG_BTN + FG_GRAY,
      onClick: () => {
        archiveActiveScreen("");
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

  // === LAYER ①: VITALS ===
  const stDot = hud.stage === "running" ? "●" : hud.stage === "rolling" ? "↻" : "○";
  const stColor = hud.stage === "running" ? FG_GREEN : hud.stage === "rolling" ? FG_YELLOW : FG_DARK;
  const stText =
    hud.stage === "running"
      ? `运行 ${hud.elapsed_sec}s`
      : hud.stage === "rolling"
      ? "预热新段…"
      : "就绪 · 原生";
  const uTurns = Number(hud.part_user_turns || 0);
  const needSecondTurn = hud.api_calls > 0 && uTurns < 2;
  const turnBadge = needSecondTurn
    ? `⚠ 提问${uTurns}/2`
    : uTurns >= 2
    ? `提问${uTurns}轮`
    : "";
  const cacheStr = hud.cache_pct != null ? `缓存${hud.cache_pct}%` : `${shortModel(hud.model)}`;
  pushRow([
    { text: ` ${stDot} ${stText} `, style: stColor },
    { text: cacheStr + (turnBadge ? " · " : ""), style: hud.cache_pct != null ? FG_GREEN : FG_DARK },
    ...(turnBadge ? [{ text: turnBadge, style: needSecondTurn ? BOLD + FG_YELLOW : FG_GREEN }] : []),
  ]);

  pushRow([
    { text: " 轮次 ", style: FG_DARK },
    { text: padWidth(`${hud.api_calls}/${hud.soft_calls}`, 6), style: BOLD + gaugeColor(callsPct) },
    { text: renderBar(callsPct, barW), style: gaugeColor(callsPct) },
  ]);
  pushRow([
    { text: " 文本 ", style: FG_DARK },
    { text: padWidth(`${Math.floor(hud.input_tokens / 1000)}K`, 6), style: BOLD + gaugeColor(tokPct) },
    { text: renderBar(tokPct, barW), style: gaugeColor(tokPct) },
  ]);
  pushSep();

  // === LAYER ②: ↻ 接续实况（动态交接展示 + 随时可切 Goal/自由）===
  const goalOn = Boolean(hud.goal_enabled);
  const autoOn = hud.auto_enabled !== false && hud.auto_max !== 0;
  const autoMaxLabel = hud.auto_max < 0 ? "∞" : String(hud.auto_max);
  const goalPill = goalOn ? "🎯Goal" : "🌊自由";
  const rHdrLeft = ` ↻ 接续 ${hud.auto_used}/${autoMaxLabel} `;
  const rGap = Math.max(1, innerW - strWidth(rHdrLeft) - strWidth(goalPill) - 4);
  pushRow([
    { text: rHdrLeft, style: autoOn ? FG_GRAY : FG_DARK },
    {
      text: goalPill,
      style: BOLD + (goalOn ? BG_BTN_GOAL + FG_WHITE : BG_BTN + FG_GRAY),
      onClick: () => {
        // Optimistic toggle!
        state.hud.goal_enabled = !state.hud.goal_enabled;
        sendEvent({ type: "action", name: "toggle_goal", arg: null });
      },
    },
    { text: " ".repeat(rGap) },
    {
      text: "[▸]",
      style: FG_CYAN,
      onClick: () => {
        state.modal = "handoff";
        state.dirty = true;
      },
    },
  ]);

  // Only show Goal line when Goal mode is active (progressive disclosure!)
  if (goalOn) {
    const gTxt = hud.pinned_goal ? hud.pinned_goal : "点右侧 [✎] 设定目标";
    const gBudget = Math.max(8, innerW - 11);
    pushRow([
      { text: " 目标 ", style: FG_CLAUDE },
      {
        text: padWidth(gTxt, gBudget),
        style: hud.pinned_goal ? FG_WHITE : FG_DARK,
        onClick: () => {
          state.cmdBarActive = true;
          state.cmdBarText = "goal " + (hud.pinned_goal || "");
          state.dirty = true;
        },
      },
      {
        text: "[✎]",
        style: BG_BTN + FG_CYAN,
        onClick: () => {
          state.cmdBarActive = true;
          state.cmdBarText = "goal " + (hud.pinned_goal || "");
          state.dirty = true;
        },
      },
    ]);
  }

  // Dynamic last rollover / continuation phrase feed
  const rs = hud.last_rollover_summary;
  if (rs && (rs.visible_phrase || rs.reason)) {
    const tag = rs.from_part === rs.to_part ? `P${rs.from_part} 收口` : `P${rs.from_part}→P${rs.to_part}`;
    const srcTag = rs.from_part === rs.to_part ? "" : (rs.synthesized ? " [兜底]" : " [AI亲写]");
    pushRow([
      { text: ` ${tag}`, style: FG_CYAN },
      ...(srcTag ? [{ text: srcTag, style: rs.synthesized ? FG_YELLOW : FG_GREEN }] : []),
      {
        text: " " + truncWidth(rs.reason || "", Math.max(4, innerW - strWidth(tag + srcTag) - 2)),
        style: FG_DARK,
        onClick: () => { state.modal = "handoff"; state.dirty = true; },
      },
    ]);
    if (rs.visible_phrase) {
      pushRow([
        {
          text: " 语: " + truncWidth(rs.visible_phrase, Math.max(8, innerW - 5)),
          style: FG_GRAY,
          onClick: () => { state.modal = "handoff"; state.dirty = true; },
        },
      ]);
    }
  } else {
    pushRow([
      {
        text: ` 脱敏 ${hud.dlp_guard ? "●ON" : "○OFF"} (洗${hud.redacted_hits}处) · 独立隔离`,
        style: hud.dlp_guard ? FG_GREEN : FG_YELLOW,
        onClick: () => {
          state.hud.dlp_guard = !state.hud.dlp_guard;
          sendEvent({ type: "action", name: "toggle_dlp", arg: null });
        },
      },
    ]);
  }

  // Primary 2-button row (context-aware highlight when approaching watermark!)
  pushRow([
    { text: " " },
    {
      text: " ↻ 立即换段 ",
      style: BOLD + (nearRollover ? BG_BTN_ACCENT + FG_WHITE : BG_BTN + FG_CYAN),
      onClick: () => sendEvent({ type: "action", name: "new_part", arg: null }),
    },
    { text: " " },
    {
      text: " + 新会话 ",
      style: BOLD + BG_BTN + FG_GREEN,
      onClick: () => sendEvent({ type: "action", name: "new_session", arg: null }),
    },
  ]);
  pushSep();

  // === LAYER ③: ⚙ 调节抽屉（Progressive Disclosure：默认收起 1 行摘要，点即展开！）===
  const summaryRight = state.tunersExpanded ? "[▾]" : "[▸]";
  const summaryTxt = state.tunersExpanded
    ? " ⚙ 调节参数"
    : ` ⚙ ${autoMaxLabel}段·${hud.soft_calls}轮·${Math.floor(hud.soft_tokens / 1000)}K·${shortModel(hud.model)}`;
  const tGap = Math.max(1, innerW - strWidth(summaryTxt) - 4);
  pushRow([
    {
      text: summaryTxt + " ".repeat(tGap),
      style: state.tunersExpanded ? BOLD + FG_WHITE : FG_DARK,
      onClick: () => { state.tunersExpanded = !state.tunersExpanded; },
    },
    {
      text: summaryRight,
      style: FG_CYAN,
      onClick: () => { state.tunersExpanded = !state.tunersExpanded; },
    },
  ]);

  if (state.tunersExpanded) {
    pushRow([
      { text: " 续接 ", style: FG_GRAY },
      {
        text: autoOn ? "ON" : "停",
        style: BOLD + (autoOn ? BG_BTN_ON + FG_GREEN : BG_BTN_OFF + FG_YELLOW),
        onClick: () => {
          state.hud.auto_enabled = !autoOn;
          sendEvent({ type: "action", name: "toggle_auto", arg: null });
        },
      },
      { text: " " },
      {
        text: "[-]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          state.hud.auto_max = state.hud.auto_max < 0 ? 200 : Math.max(0, state.hud.auto_max - 1);
          sendEvent({ type: "action", name: "adjust_auto", arg: "-1" });
        },
      },
      { text: ` ${hud.auto_used}/${autoMaxLabel} `, style: BOLD + FG_WHITE },
      {
        text: "[+]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          if (state.hud.auto_max >= 0) state.hud.auto_max = state.hud.auto_max + 1;
          sendEvent({ type: "action", name: "adjust_auto", arg: "1" });
        },
      },
    ]);

    pushRow([
      { text: " 轮次 ", style: FG_GRAY },
      {
        text: "[-]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          state.hud.soft_calls = Math.max(25, state.hud.soft_calls - 5);
          sendEvent({ type: "action", name: "adjust_calls", arg: "-5" });
        },
      },
      { text: ` ${hud.soft_calls} `, style: BOLD + FG_WHITE },
      {
        text: "[+]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          state.hud.soft_calls = Math.min(92, state.hud.soft_calls + 5);
          sendEvent({ type: "action", name: "adjust_calls", arg: "5" });
        },
      },
      { text: " 2轮", style: FG_DARK },
      {
        text: hud.guard_two_turns ? "ON" : "关",
        style: hud.guard_two_turns ? BG_BTN_ON + FG_GREEN : BG_BTN_OFF + FG_YELLOW,
        onClick: () => {
          state.hud.guard_two_turns = !state.hud.guard_two_turns;
          sendEvent({ type: "action", name: "toggle_two_turns", arg: null });
        },
      },
    ]);

    pushRow([
      { text: " 文本 ", style: FG_GRAY },
      {
        text: "[-]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          state.hud.soft_tokens = Math.max(100000, state.hud.soft_tokens - 15000);
          sendEvent({ type: "action", name: "adjust_tokens", arg: "-15000" });
        },
      },
      { text: ` ${Math.floor(hud.soft_tokens / 1000)}K `, style: BOLD + FG_WHITE },
      {
        text: "[+]",
        style: BOLD + BG_BTN + FG_CYAN,
        onClick: () => {
          state.hud.soft_tokens = Math.min(235000, state.hud.soft_tokens + 15000);
          sendEvent({ type: "action", name: "adjust_tokens", arg: "15000" });
        },
      },
      { text: " " },
      {
        text: hud.dlp_guard ? "脱敏ON" : "脱敏关",
        style: hud.dlp_guard ? BG_BTN_ON + FG_GREEN : BG_BTN_OFF + FG_YELLOW,
        onClick: () => {
          state.hud.dlp_guard = !state.hud.dlp_guard;
          sendEvent({ type: "action", name: "toggle_dlp", arg: null });
        },
      },
    ]);

    pushRow([
      { text: " 模型 ", style: FG_GRAY },
      {
        text: `[${shortModel(hud.model)}▾]`,
        style: BG_BTN + FG_WHITE,
        onClick: () => sendEvent({ type: "action", name: "cycle_model", arg: null }),
      },
      { text: " " },
      {
        text: `[${hud.effort || "xhigh"}▾]`,
        style: BG_BTN + FG_CYAN,
        onClick: () => sendEvent({ type: "action", name: "cycle_effort", arg: null }),
      },
      { text: " " },
      {
        text: "链路",
        style: BG_BTN + FG_GRAY,
        onClick: () => {
          state.modal = "parts";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_parts", arg: null });
        },
      },
    ]);
  }
  pushSep();

  // === LAYER ④: 过往会话（滚轮直选 · 乐观删除 · 8秒可撤销）===
  const sessions = hud.recent_sessions || state.allSessions || [];
  const hdrTitle = ` 过往会话(${sessions.length})`;
  const hdrGap = Math.max(1, innerW - strWidth(hdrTitle) - 10);
  pushRow([
    { text: hdrTitle, style: FG_DARK },
    { text: " ".repeat(hdrGap) },
    {
      text: "[搜]",
      style: BG_BTN + FG_CYAN,
      onClick: () => {
        state.modal = "sessions";
        state.modalAllEngines = true;
        state.modalFilter = "";
        state.modalCursor = 0;
        sendEvent({ type: "action", name: "open_sessions", arg: null });
      },
    },
    { text: " " },
    {
      text: "[清]",
      style: BG_BTN + FG_DARK,
      onClick: () => sendEvent({ type: "action", name: "prune_empty", arg: null }),
    },
  ]);

  const reserveBottom = 3; // notice/chain + sep + undo/cmd bar
  const availSessRows = Math.max(1, rows - lines.length - reserveBottom);

  pushRow([
    { text: " ● ", style: accent },
    { text: truncWidth(hud.title || "新会话", innerW - 4), style: BOLD + FG_WHITE },
  ]);

  const otherSessions = sessions.filter((s) => s.session_id !== hud.session_id);
  const listSlots = Math.max(0, availSessRows - 1);
  if (otherSessions.length === 0) {
    if (listSlots > 0) pushRow([{ text: "   (暂无其他历史会话)", style: FG_DARK }]);
  } else {
    state.sidebarSessionsScroll = Math.max(
      0,
      Math.min(state.sidebarSessionsScroll, Math.max(0, otherSessions.length - listSlots))
    );
    const slice = otherSessions.slice(state.sidebarSessionsScroll, state.sidebarSessionsScroll + listSlots);
    for (const s of slice) {
      const badge = s.engine === "claude" ? "CC" : s.engine === "gemini" ? "GM" : "CX";
      const bColor = s.engine === "claude" ? FG_CLAUDE : s.engine === "gemini" ? FG_GEMINI : FG_CYAN;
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
          onClick: () => {
            // 0ms optimistic removal + undoable trash!
            state.hud.recent_sessions = (state.hud.recent_sessions || []).filter((x) => x.session_id !== s.session_id);
            state.allSessions = state.allSessions.filter((x) => x.session_id !== s.session_id);
            state.hud.undo_deleted = { session_id: s.session_id, title: s.title };
            sendEvent({ type: "action", name: "delete_session", arg: s.session_id });
          },
        },
      ]);
    }
  }

  while (lines.length < rows - reserveBottom) lines.push(" ".repeat(innerW));

  // Notice or Part Lineage mini-line
  const msg = state.toast || hud.notice;
  if (msg) {
    pushRow([{ text: " " + msg, style: FG_YELLOW }]);
  } else {
    const chainStr = (hud.parts_chain || [])
      .slice(-3)
      .map((p) => `${p.status === "active" ? "●" : "✓"}P${p.part_index}`)
      .join(" ");
    const cLeft = ` 链路 ${chainStr || `●P${hud.part_index}`} `;
    const copyTag = state.mouseCapture ? "[复制]" : "[🖱开]";
    const cGap = Math.max(1, innerW - strWidth(cLeft) - strWidth(copyTag));
    pushRow([
      {
        text: cLeft,
        style: FG_DARK,
        onClick: () => {
          state.modal = "parts";
          state.modalCursor = 0;
          sendEvent({ type: "action", name: "open_parts", arg: null });
        },
      },
      { text: " ".repeat(cGap) },
      {
        text: copyTag,
        style: state.mouseCapture ? FG_DARK : BOLD + BG_BTN_ON + FG_GREEN,
        onClick: () => setMouseCapture(!state.mouseCapture),
      },
    ]);
  }

  pushSep();

  // Bottom bar: Undo Banner (8s after delete) OR Interactive `:` Command Bar
  if (hud.undo_deleted && !state.cmdBarActive) {
    const uTitle = truncWidth(hud.undo_deleted.title || hud.undo_deleted.session_id, Math.max(4, innerW - 15));
    const uGap = Math.max(1, innerW - strWidth(` 已删 ${uTitle}`) - 8);
    pushRow([
      { text: ` 已删 ${uTitle}` + " ".repeat(uGap), style: BG_UNDO + FG_YELLOW },
      {
        text: "[↩ 撤销]",
        style: BOLD + BG_BTN_ACCENT + FG_WHITE,
        onClick: () => {
          const sid = hud.undo_deleted.session_id;
          state.hud.undo_deleted = null;
          sendEvent({ type: "action", name: "undo_delete", arg: sid });
        },
      },
    ]);
  } else {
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
  }

  while (lines.length < rows) lines.push(" ".repeat(innerW));
  return lines.slice(0, rows);
}

// --- Overlay Modals (`sessions`, `parts`, `handoff`) ---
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
  const h = Math.max(12, Math.min(rows - 4, Math.floor(rows * 0.70)));
  const x0 = Math.floor((cols - w) / 2) + 1;
  const y0 = Math.floor((rows - h) / 2) + 1;
  const iw = w - 2;
  const buf = [];

  const title =
    state.modal === "sessions"
      ? ` 追溯过往会话 [${state.modalAllEngines ? "全部引擎" : state.hud.engine}] · Tab切范围 · Enter续接 · d删除 · Esc关闭 `
      : state.modal === "parts"
      ? ` 多段血缘链路 · Enter 从该段分支继续 · Esc 关闭 `
      : ` 接续交接实况 · Esc 关闭 `;
  const tTrunc = truncWidth(title, Math.max(4, iw - 2));
  const remBar = Math.max(0, iw - strWidth(tTrunc));
  buf.push(`\x1b[${y0};${x0}H` + BG_MODAL + FG_CYAN + "╭" + BOLD + tTrunc + RST + BG_MODAL + FG_CYAN + "─".repeat(remBar) + "╮" + RST);

  const contentRows = [];
  if (state.modal === "handoff") {
    const rs = state.hud.last_rollover_summary;
    const gMode = state.hud.goal_enabled ? `🎯 Goal 锚定: ${state.hud.pinned_goal || "(未填)"}` : "🌊 自由续接模式";
    contentRows.push(BG_MODAL + FG_CLAUDE + padWidth(" " + gMode, iw) + RST);
    contentRows.push(BG_MODAL + FG_BORDER + "─".repeat(iw) + RST);
    if (!rs) {
      contentRows.push(BG_MODAL + FG_DARK + padWidth("  (本会话尚未发生换段；换段后这里将显示本段 AI 亲写的衔接语与完整交接卡)", iw) + RST);
    } else {
      const srcLabel = rs.from_part === rs.to_part ? "等待本段 AI 亲写" : (rs.synthesized ? "应急兜底提取" : "本段 AI 亲写");
      contentRows.push(BG_MODAL + FG_CYAN + padWidth(` 切换: Part ${rs.from_part} → Part ${rs.to_part}  (${rs.reason || ""}) · 来源: ${srcLabel}`, iw) + RST);
      contentRows.push(BG_MODAL + FG_WHITE + padWidth(` 左屏衔接语: ${rs.visible_phrase || ""}`, iw) + RST);
      if (rs.redacted_rules && rs.redacted_rules.length) {
        contentRows.push(BG_MODAL + FG_GREEN + padWidth(` 已脱敏规则: ${rs.redacted_rules.join(", ")}`, iw) + RST);
      }
      contentRows.push(BG_MODAL + FG_BORDER + "─".repeat(iw) + RST);
      const xmlLines = String(rs.raw_xml || rs.next_actions || "").split(/\r?\n/);
      for (const ln of xmlLines.slice(0, Math.max(1, h - 8))) {
        contentRows.push(BG_MODAL + FG_GRAY + padWidth(" " + ln, iw) + RST);
      }
    }
  } else if (state.modal === "sessions") {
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
        const eng = s.engine === "claude" ? "CC" : s.engine === "gemini" ? "GM" : "CX";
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

// --- Master 60 FPS Frame Flush (Unified Live + Cross-Part Archived Scrollback!) ---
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
      const inst = state.activePty;
      const buf = inst.xterm.buffer.active;
      const archLen = state.archivedScrollback.length;
      const cell = buf.getNullCell();

      if (inst.isSeamlessContinuation && archLen > 0) {
        // True zero-seam unified stream: Part N trimmed output -> hairline -> Part N+1 live output (NO splash logo, NO empty gap!)
        const skip = detectLeadingBannerRows(inst);
        inst.skipTopRows = skip;
        const cursorAbs = buf.viewportY + buf.cursorY;
        let lastNonEmpty = cursorAbs;
        for (let y = Math.min(buf.length - 1, buf.viewportY + inst.rows - 1); y >= skip; y--) {
          const ln = buf.getLine(y);
          if (ln && ln.translateToString(true).trim()) {
            lastNonEmpty = Math.max(lastNonEmpty, y);
            break;
          }
        }
        const liveEnd = Math.max(skip, lastNonEmpty);
        const liveCount = liveEnd - skip + 1;
        const totalVirt = archLen + liveCount;
        const maxScroll = Math.max(0, totalVirt - rows);
        state.scrollOffset = Math.max(0, Math.min(state.scrollOffset, maxScroll));
        const topV = Math.max(0, totalVirt - rows) - state.scrollOffset;

        for (let r = 0; r < rows; r++) {
          const v = topV + r;
          let leftStr;
          if (v < archLen) {
            leftStr = clipAnsiToWidth(state.archivedScrollback[v] || "", leftW);
          } else {
            const by = skip + (v - archLen);
            leftStr = by <= liveEnd ? renderXtermRow(buf, by, leftW, cell) : " ".repeat(leftW);
          }
          const rightStr = sideRows ? `\x1b[${r + 1};${leftW + 1}H` + FG_BORDER + "│" + RST + sideRows[r] : "";
          frame += `\x1b[${r + 1};1H\x1b[2K` + leftStr + rightStr;
        }
        if (state.modal === "none" && !state.cmdBarActive && state.scrollOffset === 0) {
          const liveCursorVirt = archLen + Math.max(0, cursorAbs - skip);
          const cx = Math.min(leftW, buf.cursorX + 1);
          const cy = Math.max(1, Math.min(rows, liveCursorVirt - topV + 1));
          cursorSeq = `\x1b[${cy};${cx}H\x1b[?25h`;
        }
      } else {
        const maxScroll = archLen + buf.viewportY;
        state.scrollOffset = Math.max(0, Math.min(state.scrollOffset, maxScroll));
        const topV = archLen + buf.viewportY - state.scrollOffset;

        for (let r = 0; r < rows; r++) {
          const v = topV + r;
          let leftStr;
          if (v < archLen) {
            // Archived colored ANSI line from prior Part, safely clipped to current leftW!
            leftStr = clipAnsiToWidth(state.archivedScrollback[v] || "", leftW);
          } else {
            leftStr = renderXtermRow(buf, v - archLen, leftW, cell);
          }
          const rightStr = sideRows ? `\x1b[${r + 1};${leftW + 1}H` + FG_BORDER + "│" + RST + sideRows[r] : "";
          frame += `\x1b[${r + 1};1H\x1b[2K` + leftStr + rightStr;
        }
        if (state.modal === "none" && !state.cmdBarActive && state.scrollOffset === 0) {
          const cx = Math.min(leftW, buf.cursorX + 1);
          const cy = Math.min(rows, buf.cursorY + 1);
          cursorSeq = `\x1b[${cy};${cx}H\x1b[?25h`;
        }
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

// --- Input & Mouse Dispatcher ---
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
  } else if (clean === "handoff" || clean === "card") {
    state.modal = "handoff";
  } else if (clean === "launcher" || clean === "home") {
    archiveActiveScreen("");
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

  if (state.mode === "launcher") {
    if (kind === "M" && btn === 0) {
      let acc = 0;
      let pickedIdx = lay.engines.length - 1;
      for (let i = 0; i < lay.engines.length; i++) {
        acc += lay.widths[i] + (i > 0 ? 1 : 0);
        if (x <= acc) {
          pickedIdx = i;
          break;
        }
      }
      state.selectedSide = pickedIdx;
      adoptDualEngine(lay.engines[pickedIdx]);
    }
    return;
  }

  if (x <= lay.leftW) {
    if (kind === "M" && btn === 0) {
      state.cmdBarActive = false;
      state.dirty = true;
    } else if (btn === 64) {
      state.scrollOffset += 3;
      state.dirty = true;
    } else if (btn === 65) {
      state.scrollOffset = Math.max(0, state.scrollOffset - 3);
      state.dirty = true;
    }
    return;
  }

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

    const fkeyMatch = /^(?:\x1bO([RS])|\x1b\[(13|14|15|17|19|20|21)~)/.exec(s);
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
          archiveActiveScreen("");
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
        } else if (code === "21") {
          setMouseCapture(!state.mouseCapture);
        }
      }
      state.dirty = true;
      continue;
    }

    if (state.modal !== "none") {
      if (s === "\x1b" || (state.modal === "handoff" && (s === "\r" || s === " " || s === "q"))) {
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
        } else if (state.modal === "parts") {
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

    if (state.mode === "launcher") {
      const engs = state.launcherEngines.length ? state.launcherEngines : ["codex", "claude"];
      if (s === "\x1b" || s === "q" || s === "\x03") {
        cleanupAndExit(0);
        return;
      } else if (s.startsWith("\x1b[D") || s === "h") {
        state.selectedSide = (state.selectedSide - 1 + engs.length) % engs.length;
      } else if (s.startsWith("\x1b[C") || s === "l") {
        state.selectedSide = (state.selectedSide + 1) % engs.length;
      } else if (s === "\t") {
        state.selectedSide = (state.selectedSide + 1) % engs.length;
      } else if (s === "1" && engs.includes("codex")) {
        adoptDualEngine("codex");
      } else if (s === "2" && engs.includes("claude")) {
        adoptDualEngine("claude");
      } else if (s === "3" && engs.includes("gemini")) {
        adoptDualEngine("gemini");
      } else if (s === "\r" || s === "\n") {
        adoptDualEngine(engs[state.selectedSide] || engs[0]);
      }
      state.dirty = true;
      return;
    }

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

    // Forward 100% of remaining raw bytes verbatim straight to the real native Codex / Claude Code / Gemini CLI PTY!
    if (state.activePty && state.activePty.alive) {
      if (state.scrollOffset > 0) {
        state.scrollOffset = 0;
        state.dirty = true;
      }
      const nowMs = Date.now();
      if (nowMs - lastTypingNotifyMs >= 1000) {
        lastTypingNotifyMs = nowMs;
        sendEvent({ type: "user_typing" });
      }
      state.activePty.proc.write(s);
    }
    return;
  }
}

function cleanupAndExit(code = 0) {
  if (exiting) return;
  exiting = true;
  if (state.activePty) archiveActiveScreen("");
  killAllPtys();
  sendEvent({ type: "exit" });
  try {
    if (process.stdin.isTTY) process.stdin.setRawMode(false);
  } catch {
    // ignore
  }
  process.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l");
  if (ipcSocket && !ipcSocket.destroyed) {
    // Wait briefly for TCP write buffer (save_scrollback + exit) to flush before terminating!
    const fallback = setTimeout(() => process.exit(code), 350);
    fallback.unref();
    try {
      ipcSocket.end(() => {
        clearTimeout(fallback);
        process.exit(code);
      });
      return;
    } catch {
      clearTimeout(fallback);
    }
  }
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
