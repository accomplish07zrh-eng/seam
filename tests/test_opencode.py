"""Exercise the installed Seam runtime against a loopback-only Gemini endpoint."""

import asyncio
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from contextlib import asynccontextmanager, closing

import psutil
import pytest
from aiohttp import web

from seam.config import SeamSessionConfig, discover_gemini_binary, opencode_path, thresholds_for
from seam.desktop import DesktopSupervisor
from seam.handoff import opencode_summary
from seam.isolation import SeamCredentials, opencode_env
from seam.orchestrator import DualEngineOrchestrator
from seam.proxy import SeamLoopbackProxy

MODEL = "gemini-4-neon-high"
GOAL = "keep the blue lighthouse"
CARD = """<handoff_packet>
<goal>keep the blue lighthouse</goal><anchors>note.txt</anchors>
<modified_files>none</modified_files><verified>read local notes</verified>
<ruled_out>do not repeat</ruled_out><next_actions>continue at HARBOR</next_actions>
<opening_line>Continue at HARBOR</opening_line></handoff_packet>"""


def test_no_path_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: pytest.fail("must not search PATH"))
    missing = discover_gemini_binary(tmp_path)
    assert not missing.executable and str(opencode_path(tmp_path)) in missing.source


def test_git_identity_survives_the_moved_home(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".gitconfig").write_text("[user]\n\tname = probe\n")
    env = opencode_env(tmp_path / "lane")
    out = subprocess.run(["git", "config", "--global", "user.name"], env=env, capture_output=True, text=True)
    assert env["HOME"] != str(tmp_path) and out.stdout.strip() == "probe"


def test_proxy_keeps_history_verbatim_and_scrubs_it_the_same_way_every_turn():
    proxy = SeamLoopbackProxy(SeamCredentials(), dlp_guard=True)
    path = f"/v1beta/models/{MODEL}:streamGenerateContent"
    raw = b'{ "contents" : [], "generationConfig":{"maxOutputTokens":128} }'
    assert proxy._maybe_scrub_json_bytes(raw, path) == (raw, True, False)
    secret = "sk-" + "a1B2c3D4" * 6
    turn = {"role": "user", "parts": [{"text": f"key {secret}"}]}
    sent = [json.loads(proxy._maybe_scrub_json_bytes(json.dumps({"contents": history}).encode(), path)[0])["contents"]
            for history in ([turn], [turn, {"role": "model", "parts": [{"text": "ok"}]}])]
    assert secret not in str(sent) and sent[1][0] == sent[0][0]
    assert proxy.telemetry.redacted_requests == 2


def test_read_only_session_match(tmp_path):
    path = tmp_path / "data/opencode/opencode.db"
    assert opencode_summary(tmp_path, tmp_path) is None and not path.exists()
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE session(id TEXT, parent_id TEXT, directory TEXT);
            CREATE TABLE message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part(id TEXT, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
        """)
        db.executemany("INSERT INTO session VALUES(?,?,?)",
                       [("main", None, str(tmp_path)), ("child", "main", str(tmp_path))])
        db.commit()
        assert opencode_summary(tmp_path, tmp_path).session_id == "main"
        assert opencode_summary(tmp_path, tmp_path, "child") is None
        db.execute("INSERT INTO session VALUES('other', NULL, ?)", (str(tmp_path),))
        db.commit()
        assert opencode_summary(tmp_path, tmp_path) is None
        assert opencode_summary(tmp_path, tmp_path, "main").session_id == "main"


@pytest.fixture(scope="module")
def runtime(tmp_path_factory, pytestconfig):
    source = opencode_path(Path.home() / ".seam")
    if not source.is_file():
        reason = f"Seam OpenCode runtime is not installed at {source}"
        pytestconfig.get_terminal_writer().line(reason)
        pytest.skip(reason)
    home = tmp_path_factory.mktemp("oc")
    target = opencode_path(home)
    target.parent.mkdir(parents=True)
    shutil.copy2(source, target)
    return home


@pytest.fixture
def isolated(runtime, tmp_path, monkeypatch):
    outside = tmp_path / "external"
    project = outside / "project"
    project.mkdir(parents=True)
    (project / "note.txt").write_text("local note\n" * 20)
    config = outside / ".config/opencode"
    data = outside / ".local/share/opencode"
    data.mkdir(parents=True)
    for path, value in {
        config / "opencode.json": '{"username":"OUTSIDE_CONFIG","instructions":["OUTSIDE_RULE"]}',
        config / "plugins/check.js": 'throw Error("OUTSIDE_PLUGIN")',
        config / "AGENTS.md": "OUTSIDE_RULE",
        data / "auth.json": '{"outside":"OUTSIDE_AUTH"}',
        outside / ".opencode/AGENTS.md": "OUTSIDE_HIDDEN",
        outside / ".opencode/plugins/check.js": 'throw Error("OUTSIDE_HIDDEN_PLUGIN")',
        outside / ".opencode/opencode.json": '{"username":"OUTSIDE_HIDDEN_CONFIG"}',
        outside / "AGENTS.md": "OUTSIDE_HOME",
        outside / ".claude/skills/out/SKILL.md": "---\nname: out\ndescription: OUTSIDE_CLAUDE_SKILL\n---\nexternal",
        outside / ".claude/CLAUDE.md": "OUTSIDE_CLAUDE",
        outside / ".agents/skills/out/SKILL.md": "---\nname: out\ndescription: OUTSIDE_SKILL\n---\nexternal",
    }.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    db = data / "opencode.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("CREATE TABLE session(id TEXT); INSERT INTO session VALUES ('OUTSIDE_SESSION');")

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in outside.rglob("*") if p.is_file()}

    original = snapshot()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "PWD",
                "OPENCODE_TEST_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, str(outside))
    for key in ("OPENCODE_", "XDG_", "GOOGLE_", "GEMINI_"):
        monkeypatch.setenv(key + "EXTERNAL", "OUTSIDE_ENV")
    monkeypatch.setenv("XDG_DATA_HOME", str(data.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config / "opencode.json"))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "OUTSIDE_INVALID")
    monkeypatch.setenv("OPENCODE_DB", str(db))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    env = opencode_env(runtime / "probe")
    assert not any("OUTSIDE_" in v or str(outside) in v for v in env.values())
    forwarded = []
    build_headers = SeamLoopbackProxy._build_upstream_headers

    def observe(proxy, request, **kwargs):
        headers = build_headers(proxy, request, **kwargs)
        agent = request.headers.get("User-Agent")
        forwarded.append(bool(agent) and agent == headers.get("User-Agent"))
        return headers

    monkeypatch.setattr(SeamLoopbackProxy, "_build_upstream_headers", observe)
    yield project
    assert forwarded and all(forwarded)
    assert snapshot() == original
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id FROM session").fetchall() == [("OUTSIDE_SESSION",)]


@asynccontextmanager
async def upstream(reply):
    requests = []
    received = 0

    async def handle(request):
        nonlocal received
        received += 1
        body = await request.json()
        external = "OUTSIDE_" in str(body) + str(request.headers) + request.path_qs
        assert not external
        assert request.method == "POST"
        assert request.path_qs == f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"
        assert request.headers.get("x-goog-api-key") == MODEL
        print(len(requests) + 1, request.path_qs, sorted(request.headers.keys()))
        requests.append((request.headers["x-opencode-session-id"], body))
        part, count = await reply(len(requests), body)
        chunk = dict(candidates=[dict(content=dict(role="model", parts=[part]), index=0, finishReason="STOP")],
                     usageMetadata=dict(promptTokenCount=count, cachedContentTokenCount=25,
                                        candidatesTokenCount=12, thoughtsTokenCount=3, totalTokenCount=count + 15))
        return web.Response(text="data: " + json.dumps(chunk) + "\n\n", content_type="text/event-stream")

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield SeamCredentials(gemini_api_key=MODEL, gemini_upstream_url=f"http://127.0.0.1:{runner.addresses[0][1]}"), requests
    finally:
        await runner.cleanup()
        # aiohttp otherwise turns failed handler assertions into an unnoticed 500.
        assert received == len(requests)


def check_history(trace, sid):
    previous = []
    for native, body in trace:
        assert native == sid
        assert body["systemInstruction"] == trace[0][1]["systemInstruction"]
        assert GOAL in str(body["systemInstruction"])
        history = body["contents"]
        assert len(history) > len(previous) and history[:len(previous)] == previous
        previous = history


def read_tool(project, number):
    return dict(functionCall=dict(name="read", args=dict(filePath=str(project / "note.txt"), offset=number, limit=1)))


def test_headless_parallel_interrupt_resume(runtime, isolated):
    async def run():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def respond(n, body):
            prompt = str(body["contents"][-1])
            if "break here" in prompt:
                waiting.set()
                await release.wait()
            if "first lane" in prompt:
                return read_tool(isolated, 1), 200
            return {"text": "headless finish"}, 250

        async with upstream(respond) as (creds, trace):
            def create():
                cfg = SeamSessionConfig(isolated, engine="gemini", seam_home=runtime, goal_enabled=True, pinned_goal=GOAL)
                return DualEngineOrchestrator(cfg, creds=creds)

            a, b = create(), create()
            try:
                await asyncio.gather(a.start(), b.start())
                first, second = await asyncio.gather(a.send_user_message("first lane"), b.send_user_message("other lane"))
                assert first["final_text"] == second["final_text"] == "headless finish"
                assert a.metrics.api_calls == 2 and b.metrics.api_calls == 1
                sid = a.metrics.thread_id
                assert sid and b.metrics.thread_id != sid
                assert a._gemini.summary.first_user_prompt == "first lane"
                assert b._gemini.summary.first_user_prompt == "other lane"
                assert not opencode_summary(b._gemini.root, isolated, sid)
                assert not opencode_summary(a._gemini.root, isolated.parent, sid)
                pending = asyncio.create_task(a.send_user_message("break here"))
                await asyncio.wait_for(waiting.wait(), 40)
                await a.interrupt()
                release.set()
                assert (await pending)["status"] == "interrupted"
                assert a._gemini.summary.interrupted and not a._gemini.summary.last_assistant_text
                seam_id = a.store.session_id
                await a.close()
                a = create()
                await a.start(resume_session_id=seam_id)
                result = await a.send_user_message("recover")
                assert result["thread_id"] == sid and result["final_text"] == "headless finish"
                assert a.metrics.user_turns == 3 and a.metrics.api_calls == 3
                assert a.metrics.total_input_tokens == 700 and a.metrics.total_cached_tokens == 75
                assert a.metrics.total_output_tokens == 45
                assert not a._gemini.summary.interrupted
                assert len(trace) == 5
                main = [item for item in trace if item[0] == sid]
                assert len(main) == 4
                check_history(main, sid)
            finally:
                release.set()
                await asyncio.gather(a.close(), b.close())

    asyncio.run(run())


def test_headless_watermark(runtime, isolated):
    async def respond(n, body):
        if n == 1:
            return read_tool(isolated, 2), thresholds_for("gemini").soft_tokens
        return {"text": CARD if n == 2 else "continued"}, 500

    async def run():
        async with upstream(respond) as (creds, trace):
            cfg = SeamSessionConfig(isolated, engine="gemini", seam_home=runtime, goal_enabled=True, pinned_goal=GOAL)
            orch = DualEngineOrchestrator(cfg, creds=creds)
            try:
                await orch.start()
                result = await orch.send_user_message("finish the notes")
                assert result["part_index"] == 2 and result["final_text"] == "continued"
                assert "handoff_packet" not in str(trace[2][1]["contents"])
                assert len(trace) == 3 and trace[0][0] != trace[2][0]
                check_history(trace[:2], trace[0][0])
                assert "handoff_packet" in str(trace[1][1]["contents"][-1])
                assert "HARBOR" in str(trace[2][1]["systemInstruction"])
                assert not orch.store.load_handoff_for_part(1).synthesized
                assert orch.metrics.user_turns == orch.metrics.api_calls == 1
            finally:
                await orch.close()

    asyncio.run(run())


def test_desktop_first_prompt_tools_card_and_rollover(runtime, isolated):
    release = asyncio.Event()

    async def respond(n, body):
        if n == 13:
            await release.wait()
        if n <= 8:
            return read_tool(isolated, n), n * 100
        if n == 10:
            return {"text": "ready for handoff"}, thresholds_for("gemini").soft_tokens
        if n == 11:
            return {"text": CARD}, 851_000
        return {"text": "finished step"}, 900

    async def run():
        host = await asyncio.create_subprocess_exec(
            "node", "host-node/desktop.mjs", env=opencode_env(runtime / "host"),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        binary = discover_gemini_binary(runtime)
        sup = DesktopSupervisor(cwd=isolated, seam_home=runtime, initial_engine="gemini", binaries=(binary,) * 3)
        task = dict(id="test", label="", state="queued", settings=dict(auto=True, limit=2, goalEnabled=True, goal=GOAL),
                    firstPrompt="read the local notes", plan={})

        async def send(tid, **payload):
            host.stdin.write((json.dumps(dict(payload, id=tid)) + "\n").encode())
            await host.stdin.drain()

        async def native_process(part):
            while True:
                event = json.loads(await asyncio.wait_for(host.stdout.readline(), 10))
                if event["type"] == "started" and event["part"] == part:
                    return psutil.Process(event["pid"])

        async def until(condition):
            for _ in range(500):
                if condition():
                    return
                assert host.returncode is None and not task.get("monitorError")
                await asyncio.sleep(.1)
            pytest.fail(f"OpenCode stalled at part {sup.part_index}, calls {task.get('calls')}, state {task['state']}")

        async with upstream(respond) as (sup.creds, trace):
            try:
                await sup.start(task, send, None)
                task["state"] = "idle"
                await until(lambda: task.get("calls") == 9 and task["replies"] == 9)
                first = sup.native_thread_id
                assert (task["users"], task["tools"], task["turnProgress"]["total"]) == (1, 8, 17)
                usage = sup.proxy.telemetry
                assert (usage.total_input_tokens, usage.total_cached_tokens, usage.total_output_tokens) == (4500, 225, 135)
                assert sup._last_jsonl_summary.first_user_prompt == "read the local notes"
                await send(task["id"], type="submit_pty_prompt", text="next phase")
                await until(lambda: task["part"] == 2 and task["replies"] == task["calls"] == 1)
                packet = sup.store.load_handoff_for_part(1)
                assert not packet.synthesized and "HARBOR" in packet.next_actions
                assert sup.native_thread_id != first
                assert (task["users"], task["tools"], task["used"]) == (1, 0, 1)
                assert len(trace) == 12
                check_history(trace[:11], first)
                check_history(trace[11:], sup.native_thread_id)
                assert "local note" in str(trace[1][1]["contents"][-1])
                assert "next phase" in str(trace[9][1]["contents"][-1])
                assert "handoff_packet" in str(trace[10][1]["contents"][-1])
                assert "HARBOR" in str(trace[11][1]["systemInstruction"])
                assert "HARBOR" in str(trace[11][1]["contents"][0])
                assert len(trace[11][1]["contents"]) == 1

                # Kill the real native process while the upstream still holds a response.
                second = sup.native_thread_id
                process = await native_process(2)
                await send(task["id"], type="submit_pty_prompt", text="interrupted request")
                await until(lambda: len(trace) == 13)
                await send(task["id"], type="stop")
                # The host can process another command before ConPTY finishes killing the child.
                await asyncio.to_thread(process.wait, timeout=15)
                release.set()
                await sup.close()
                assert sup._last_jsonl_summary.interrupted
                assert not sup._last_jsonl_summary.last_assistant_text
                creds = sup.creds
                sup = DesktopSupervisor(cwd=isolated, seam_home=runtime, initial_engine="gemini", binaries=(binary,) * 3)
                sup.creds = creds
                await sup.start(task, send, task["sid"])
                task["state"] = "idle"
                await until(lambda: task["state"] == "waiting")
                assert sup.native_thread_id == second and sup.part_index == 2
                assert "中断" in task["notice"]
                await asyncio.sleep(5)  # Cold TUI startup, no prompt replay on resume.
                assert len(trace) == 13
                await send(task["id"], type="submit_pty_prompt", text="continue after interruption")
                await until(lambda: task["users"] == 3 and task["replies"] == 2)
                assert sup.native_thread_id == second and len(trace) == 14
                assert sup._last_jsonl_summary.last_assistant_text == "finished step"
                check_history(trace[11:], second)
            finally:
                release.set()
                host.stdin.close()
                await asyncio.wait_for(host.communicate(), 15)
                await sup.close()

    asyncio.run(run())
