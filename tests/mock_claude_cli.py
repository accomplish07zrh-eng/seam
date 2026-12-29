"""Offline mock `claude -p --input-format stream-json --output-format stream-json` for E2E tests (zero API calls)."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid


class MockClaudeCli:
    def __init__(self) -> None:
        self.session_id = f"cc_{uuid.uuid4().hex[:10]}"
        self._steers: list[str] = []

    def emit(self, obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    async def run(self) -> None:
        self.emit({"type": "system", "subtype": "init", "session_id": self.session_id, "model": "gpt-6.3-astra"})
        loop = asyncio.get_running_loop()
        active_task: asyncio.Task | None = None
        while True:
            raw = await loop.run_in_executor(None, sys.stdin.readline)
            if not raw:
                break
            raw = raw.strip()
            if not raw:
                continue
            msg = json.loads(raw)
            content = str((msg.get("message") or {}).get("content") or "")
            if active_task is not None and not active_task.done():
                self._steers.append(content)
                continue
            self._steers.clear()
            active_task = asyncio.create_task(self._handle_turn(content))

    async def _handle_turn(self, prompt: str) -> None:
        has_handoff = "<handoff_packet" in prompt
        m = re.findall(r"\[STEPS=(\d+)\]", prompt)
        steps = int(m[-1]) if m else 2
        if has_handoff:
            nm = re.search(r"\[NEXT_STEPS=(\d+)\]", prompt)
            if nm:
                steps = int(nm.group(1))
        trigger_compact_err = "[COMPACT_400]" in prompt and not has_handoff

        steered_soft = False
        for step in range(1, steps + 1):
            await asyncio.sleep(0.02)
            self.emit(
                {
                    "type": "assistant",
                    "session_id": self.session_id,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "Bash", "input": {"command": f"echo step-{step}"}}],
                        "usage": {
                            "input_tokens": 10_000,
                            "cache_read_input_tokens": 70_000,
                            "cache_creation_input_tokens": 5_000,
                            "output_tokens": 200,
                        },
                    },
                }
            )
            if trigger_compact_err and step >= 2:
                self.emit(
                    {
                        "type": "result",
                        "session_id": self.session_id,
                        "is_error": True,
                        "result": "本站不支持上下文压缩，请直接新开一个会话继续",
                    }
                )
                return
            await asyncio.sleep(0.02)
            if any('mode="soft_stop"' in s for s in self._steers):
                steered_soft = True
                break

        if steered_soft:
            txt = (
                "<handoff_packet>\n"
                "  <goal>Claude task [NEXT_STEPS=2]</goal>\n"
                "  <anchors>app/router.ts:10-40</anchors>\n"
                "  <modified_files>app/router.ts</modified_files>\n"
                "  <verified>npm test ok</verified>\n"
                "  <ruled_out>no compact</ruled_out>\n"
                "  <next_actions>1. finish router tests</next_actions>\n"
                "</handoff_packet>"
            )
        else:
            txt = f"CLAUDE_DONE(sid={self.session_id}, has_handoff={has_handoff}, steps={steps})"
        self.emit(
            {
                "type": "assistant",
                "session_id": self.session_id,
                "message": {"role": "assistant", "content": [{"type": "text", "text": txt}]},
            }
        )
        self.emit({"type": "result", "session_id": self.session_id, "is_error": False, "result": txt})


if __name__ == "__main__":
    # Match the native CLI wire format even on Windows with a legacy code page.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(MockClaudeCli().run())
