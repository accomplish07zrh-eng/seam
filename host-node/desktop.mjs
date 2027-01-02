// One private pipe to the Python service, one real PTY per task. No HUD in the byte stream.
import readline from "node:readline";
import pty from "@lydell/node-pty";
import headless from "@xterm/headless";
import serialize from "@xterm/addon-serialize";

const sessions = new Map();
let watched = new Set();

// Batch all lanes in this host, including hidden terminals. No PTY text leaves here.
const pulses = new Map();
let pulseTimer;
function pulse(slot, length) {
  pulses.set(slot.id, Math.min(4096, (pulses.get(slot.id) || 0) + length));
  if (!pulseTimer) pulseTimer = setTimeout(() => {
    pulseTimer = null;
    if (pulses.size) send("", "pulse", { lanes: Object.fromEntries(pulses) });
    pulses.clear();
  }, 400);
}

// The wall reads the already-rendered screen. It never attaches to or resizes a PTY.
function preview(slot) {
  if (!watched.has(slot.id) || slot.previewTimer || !slot.live) return;
  slot.previewTimer = setTimeout(() => {
    slot.previewTimer = null;
    if (!watched.has(slot.id) || sessions.get(slot.id) !== slot || !slot.live) return;
    const buffer = slot.live.screen.buffer.active;
    const lines = [];
    for (let i = buffer.length - 1; i >= buffer.baseY && lines.length < 32; --i) {
      const text = buffer.getLine(i)?.translateToString(true).trim();
      if (text && !/^[─━═╭╮╰╯│ ]+$/.test(text)) lines.unshift(text);
    }
    const text = lines.join("\n");
    if (slot.lastPreview !== text) {
      slot.lastPreview = text;
      send(slot.id, "preview", { text });
    }
  }, slot.slow?650:150);
}
const send = (id, type, fields = {}) => process.stdout.write(JSON.stringify({ id, type, ...fields }) + "\n");

// Inspect the bottom of the live viewport locally. Never send prompts or answer a permission request.
function activity(slot, term) {
  if (!term.monitor || term.check) return;
  term.check = setTimeout(() => {
    term.check = null;
    if (term.closed || slot.live !== term) return;
    const b = term.screen.buffer.active;
    const lines = [];
    for (let i = b.length - 1; i >= b.baseY && lines.length < 10; i--) {
      const text = b.getLine(i)?.translateToString(true).trim();
      if (text) lines.push(text);
    }
    const bottom = lines.reverse().join(" ");
    const permission = /would you like to (?:run|allow|proceed)|do you (?:want to proceed|trust the files)|allow (?:this|once)|需要授权|是否允许|是否信任/i.test(bottom)
      && /yes|no,|esc(?:ape)?|enter to|allow once|允许一次|确认|拒绝/i.test(bottom);
    const failure = lines.find(l=>/error:|failed:|exception:|测试失败|错误[:：]/i.test(l));
    if (failure && bottom!==term.bottom && failure===term.failure) term.repeats++;
    else if (failure!==term.failure) term.repeats=0;
    term.bottom=bottom;
    term.failure=failure;
    const loop = term.repeats>=5;
    if (loop!==term.loop || permission !== term.permission || Date.now() - term.lastReport > 15000) {
      term.lastReport = Date.now();
      term.permission = permission;
      term.loop=loop;
      send(slot.id, "activity", { permission, loop });
    }
  }, 1200);
}

function dispose(term) {
  if (!term || term.closed) return;
  term.closed = true;
  clearTimeout(term.check);
  clearTimeout(term.timer);
  try { term.proc.kill(); } catch {}
  term.screen.dispose();
}

function destroy(slot) {
  dispose(slot.pending);
  dispose(slot.live);
  watched.delete(slot.id);
  clearTimeout(slot.previewTimer);
  pulses.delete(slot.id);
  sessions.delete(slot.id);
}

function snapshot(slot) {
  const term = slot.live;
  if (!slot.attached || !term) return;
  // Queue behind outstanding parser writes so the next delta cannot be duplicated.
  const version = slot.version = (slot.version || 0) + 1;
  term.screen.write("", () => {
    if (slot.live !== term || term.closed || !slot.attached || version !== slot.version) return;
    const data = term.serializer.serialize({ scrollback: 1500 });
    send(slot.id, "snapshot", { data: slot.past + data, part: term.part });
    slot.ready = true;
  });
}

function activate(slot, next) {
  if (slot.pending !== next || next.closed) return;
  const old = slot.live;
  if (old) {
    const buffer = old.screen.buffer.active;
    const lines = [];
    for (let i = Math.max(0, buffer.length - 1200); i < buffer.length; ++i)
      lines.push(buffer.getLine(i)?.translateToString(true) ?? "");
    const tail = lines.join("\r\n").trimEnd();
    // Display-only scrollback. Never write these bytes to the new process.
    slot.past = (slot.past + tail + "\r\n\x1b[90m────  ◇  " + next.divider +
      "  ────\x1b[0m\r\n").split("\r\n").slice(-1800).join("\r\n");
    dispose(old);
  }
  slot.live = next;
  slot.pending = null;
  slot.ready = false;
  send(slot.id, "started", { part: next.part, pid: next.proc.pid });
  snapshot(slot);
  preview(slot);
  activity(slot,next);
}

function spawn(slot, cmd) {
  if (slot.pending) throw Error("Terminal already starting");
  const { cols, rows } = slot;
  const proc = pty.spawn(cmd.program, cmd.args, {
    cols, rows, cwd: cmd.cwd, env: cmd.env, name: "xterm-256color", useConpty: true
  });
  const screen = new headless.Terminal({ cols, rows, scrollback: 2500, allowProposedApi: true });
  const serializer = new serialize.SerializeAddon();
  screen.loadAddon(serializer);
  const t = { proc, screen, serializer, part: cmd.part_index, divider: cmd.divider_label, monitor:cmd.monitor };
  slot.pending = t;
  // The headless emulator answers queries also while all windows are closed.
  screen.onData(data => { if (!t.closed) proc.write(data); });
  proc.onData(data => {
    if (t.closed) return;
    screen.write(data, () => {
      if (slot.pending === t) {
        if (!t.timer) t.timer = setTimeout(() => activate(slot, t), 120);
      } else if (!t.closed && slot.live === t) {
        pulse(slot, data.length);
        preview(slot);
        activity(slot,t);
        if (slot.attached && slot.ready) send(slot.id, "data", { data });
      }
    });
  });
  if (!slot.live) activate(slot, t);
  else setTimeout(() => {
    if (slot.pending !== t || t.timer) return;
    slot.pending = null;
    dispose(t);
    send(slot.id, "error", { message: "新终端在 30 秒内没有输出，已保留旧画面" });
  }, 30000).unref();
  proc.onExit(({ exitCode }) => {
    if (t.closed) return;
    if (slot.pending === t) {
      slot.pending = null;
      dispose(t);
      send(slot.id, "error", { message: "新终端启动失败，旧画面已保留" });
    } else if (slot.live === t && !slot.pending) {
      destroy(slot);
      send(slot.id, "exit", { code: exitCode });
    }
  });
}

// How often the end of a paste, or a CLI's stand-in for a long one, shows on screen.
function pasteMarks(term, text) {
  const buffer = term.screen.buffer.active;
  let shown = "";
  for (let i = buffer.baseY; i < buffer.length; ++i) shown += buffer.getLine(i)?.translateToString(true) ?? "";
  shown = shown.replace(/\s/g, "");
  const tail = text.replace(/\s/g, "").slice(-12);
  return (tail ? shown.split(tail).length - 1 : 0) + (shown.match(/\[Pasted/g)?.length ?? 0);
}

function handle(cmd) {
  if (cmd.type === "ping") return send("", "pong");
  if (cmd.type === "watch") {
    const next = new Set(cmd.ids);
    for(const slot of sessions.values())slot.slow=cmd.slow;
    for (const id of watched) {
      if (!next.has(id) && sessions.has(id)) sessions.get(id).lastPreview = undefined;
    }
    const previous = watched;
    watched = next;
    for (const id of watched) {
      if (!previous.has(id) && sessions.has(id)) preview(sessions.get(id));
    }
    return;
  }
  if (cmd.type === "search") {
    const query = cmd.query.toLowerCase();
    for (const slot of sessions.values()) {
      const term = slot.live;
      if (!term) continue;
      const b = term.screen.buffer.active;
      const lines = slot.past.split("\r\n");
      for (let i = 0; i < b.length; ++i) lines.push(b.getLine(i)?.translateToString(true) || "");
      const matches = lines.filter(x => x.trim() && x.toLowerCase().includes(query)).slice(-40);
      if (matches.length) send(slot.id,"matches",{token:cmd.token, lines:matches});
    }
    return;
  }
  const id = cmd.id;
  let slot = sessions.get(id);
  if (!slot && cmd.type === "spawn_pty") {
    slot = { id, cols: cmd.cols || 100, rows: cmd.rows || 30, past: "", attached: cmd.attached || false };
    sessions.set(id, slot);
  }
  const acknowledge = ok => {
    if (cmd.token) send(id, "submitted", { token: cmd.token, ok });
  };
  if (!slot) return acknowledge(false);
  const t = slot.live;
  switch (cmd.type) {
    case "spawn_pty": spawn(slot, cmd); break;
    case "attach":
      slot.attached = true;
      slot.ready = false;
      snapshot(slot);
      break;
    case "detach": slot.attached = slot.ready = false; break;
    case "resize":
      if (slot.cols === cmd.cols && slot.rows === cmd.rows) break;
      slot.cols = cmd.cols;
      slot.rows = cmd.rows;
      for (const term of [t, slot.pending]) {
        if (!term || term.closed) continue;
        term.screen.resize(slot.cols, slot.rows);
        term.proc.resize(slot.cols, slot.rows);
      }
      break;
    case "screen": {
      if (!t) break;
      const buffer = t.screen.buffer.active, lines = [];
      for (let i=buffer.length-1; i>=0 && lines.length<cmd.lines; --i) {
        const text=buffer.getLine(i)?.translateToString(true) || "";
        if (text || lines.length) lines.unshift(text);
      }
      send(slot.id,"screen",{token:cmd.token,text:lines.join("\n").slice(-40000)});
      break;
    }
    case "send_pty_input":
      if (!t || t.closed || slot.pending) return acknowledge(false);
      t.proc.write(cmd.text);
      acknowledge(true);
      break;
    case "submit_pty_prompt": {
      const blocked = () => t.closed || slot.live !== t || slot.pending || (cmd.token && (t.permission || t.loop));
      if (!t || blocked()) return acknowledge(false);
      const text = cmd.multiline ? cmd.text : cmd.text.replace(/[\r\n]+/g, " ");
      const before = pasteMarks(t, text), started = Date.now();
      t.proc.write("\x1b[200~" + text + "\x1b[201~");
      const enter = () => {
        if (blocked()) return acknowledge(false);
        try {
          t.proc.write("\r");
          acknowledge(true);
        } catch (e) {
          if (cmd.token) acknowledge(false);
          else send(id, "error", {message:e.message});
        }
      };
      // A busy CLI may take seconds to draw the paste. Enter sent earlier is lost and the prompt stays unsent.
      const wait = () => {
        if (!blocked() && pasteMarks(t, text) <= before && Date.now() - started < 5000) setTimeout(wait, 100);
        else setTimeout(enter, 350);
      };
      setTimeout(wait, 100);
      break;
    }
    case "stop": destroy(slot); break;
  }
}

const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on("line", line => {
  let cmd;
  try { cmd = JSON.parse(line); handle(cmd); }
  catch (e) { send(cmd?.id, "error", { message: e.message }); }
});
input.on("close", () => {
  for (const slot of sessions.values()) destroy(slot);
  process.exit(0);
});
