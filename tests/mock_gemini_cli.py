"""Offline mock Gemini CLI (`-p <prompt> -o stream-json --session-id / --resume`) for seam E2E tests."""

from __future__ import annotations

import json
import sys
import uuid


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    args = sys.argv[1:]
    sid = str(uuid.uuid4())
    prompt = ""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--session-id", "--resume", "-r") and i + 1 < len(args):
            sid = args[i + 1]
            i += 2
        elif a in ("-p", "--prompt") and i + 1 < len(args):
            prompt = args[i + 1]
            i += 2
        else:
            i += 1

    _emit({"type": "init", "session_id": sid, "model": "gemini-4-neon"})
    _emit({"type": "message", "role": "user", "content": prompt})
    _emit({"type": "tool_use", "tool_name": "run_shell_command", "parameters": {"command": "pytest -q"}})
    _emit({"type": "message", "role": "assistant", "content": f"GEMINI_DONE: {prompt[:40]}", "delta": True})
    _emit(
        {
            "type": "result",
            "status": "success",
            "stats": {
                "total_tokens": 45_300,
                "input_tokens": 45_000,
                "output_tokens": 300,
                "cached": 36_000,
            },
        }
    )
    return 0


if __name__ == "__main__":
    # Match the native CLI wire format even on Windows with a legacy code page.
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
