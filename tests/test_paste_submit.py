"""Enter must wait until a busy CLI has drawn the pasted prompt."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(
    not shutil.which("node") or not (ROOT / "host-node/node_modules").exists(),
    reason="install host-node dependencies first",
)

# Like a real TUI under load: it reads nothing for a while, and an Enter that
# arrives in the same read as the paste belongs to the paste.
CLI = r"""
process.stdin.setRawMode(true);
process.stdin.pause();
process.stdout.write("ready\r\n");
const nap = ms => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
let drawn = false;
process.stdin.on("data", d => {
  const s = d.toString();
  if (s.includes("\x1b[201~")) { nap(1200); process.stdout.write(STAND_IN ?? s.replace(/\x1b\[20[01]~|\r/g, "")); setTimeout(() => drawn = true, 50); }
  else if (s === "\r") process.stdout.write(drawn ? "\r\nSENT\r\n" : "\r\nLOST\r\n");
});
process.stdin.resume();
"""


@pytest.mark.parametrize("stand_in", [None, "[Pasted text #1 +3 lines]"])
def test_enter_waits_for_a_slow_cli_to_draw_the_paste(tmp_path, stand_in):
    cli = tmp_path / "cli.js"
    cli.write_text(f"const STAND_IN = {json.dumps(stand_in)};\n" + CLI, encoding="utf-8")
    host = subprocess.Popen(
        ["node", "host-node/desktop.mjs"], cwd=ROOT, text=True, encoding="utf-8",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    def send(**cmd):
        host.stdin.write(json.dumps({"id": "t", **cmd}) + "\n")
        host.stdin.flush()

    try:
        send(type="spawn_pty", program=shutil.which("node"), args=[str(cli)], cwd=str(tmp_path),
             env=dict(os.environ), part_index=1, divider_label="", attached=True)
        seen, sent, deadline = "", False, time.time() + 20
        while time.time() < deadline and "SENT" not in seen and "LOST" not in seen:
            event = json.loads(host.stdout.readline())
            seen += str(event.get("data", ""))
            if not sent and "ready" in seen:
                sent = True
                send(type="submit_pty_prompt", text="write the handoff card now please")
        assert "SENT" in seen and "LOST" not in seen
    finally:
        host.kill()
