"""Desktop handoff regression. Real supervisor, isolated logs and a fake PTY."""

import asyncio
import json
import sqlite3
import uuid
import time
from contextlib import asynccontextmanager

import pytest

from seam.config import BinaryInfo
from seam.desktop import Broker, DesktopSupervisor
from seam.isolation import SeamCredentials
from seam.config import thresholds_for

AT = thresholds_for("codex")


@asynccontextmanager
async def lane(home):
    broker = Broker(home)
    fake = BinaryInfo("codex", "fake", "0", "mock")
    sup = DesktopSupervisor(cwd=home, seam_home=home, initial_engine="codex", binaries=(fake,) * 3)
    sup.creds = SeamCredentials(api_key="unit-test")
    task = broker.tasks[
        broker.add(dict(engine="codex", cwd=str(home), title="work", settings=dict(auto=True, limit=2)))
    ]
    sent = []

    async def capture(tid, **msg):
        sent.append(msg)

    try:
        await sup.start(task, capture, None)
        task.update(state="idle")
        yield sup, sent
    finally:
        await sup.close()
        broker.guard.close()


def record(sup, role, text):
    path = sup._bound_jsonl_path
    with path.open("a", encoding="utf8") as f:
        f.write(
            json.dumps(dict(type="response_item", payload=dict(type="message", role=role, content=text)))
            + "\n"
        )


def first_turn(sup, *, manual=True, count=16):
    sup.native_thread_id = f"native-{sup.part_index}"
    sup._bound_jsonl_path = sup.seam_home / f"native-{sup.part_index}.jsonl"
    sup.entered = manual
    record(sup, "user", "continue work")
    for i in range(count):
        record(sup, "assistant", f"progress {i}")
    sup._sync_native_jsonl_metadata()
    t = sup.proxy.telemetry
    t.last_status_code = 200
    t.last_activity_ts = time.time() - 10
    return t


async def until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.03)

    await asyncio.wait_for(poll(), 6)


def finish(sup, t, prompt, text):
    record(sup, "user", prompt)
    record(sup, "assistant", text)
    t.api_calls += 1
    t.in_flight = 0
    t.last_response_has_tool_call = False
    t.last_activity_ts = time.time() - 10


def test_first_message_then_closing_turn_twice(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            for part in (1, 2):
                sup.task.update(state="idle")
                t = first_turn(sup, manual=part == 1)
                t.api_calls = AT.soft_calls if part == 1 else 34
                t.last_input_tokens = AT.soft_tokens if part == 2 else 183009
                if part == 1:
                    # A continuous tool loop must request the card at the soft point, not drain the session.
                    t.last_response_has_tool_call = True
                    t.in_flight = 1
                    await until(lambda: sup._pending_safe_stop is not None)
                    assert len(sent) == 1
                    t.in_flight = 0
                    sup._on_proxy_telemetry(t)
                    sup._on_proxy_telemetry(t)
                await until(lambda: sent[-1]["type"] == "submit_pty_prompt")
                assert "<handoff_packet>" in sent[-1]["text"]
                assert sup._logged_turns() == 1 and not sup.task["ready"]
                assert sup.manual == int(part == 1)
                assert sup._part_auto_user_turns == part
                assert sum(m["type"] == "submit_pty_prompt" for m in sent) == part
                t.in_flight = 1
                await asyncio.sleep(0.55)
                assert sup.part_index == part
                finish(
                    sup,
                    t,
                    sent[-1]["text"],
                    "<handoff_packet><opening_line>continue task</opening_line>"
                    "<goal>task</goal><next_actions>verify changes</next_actions></handoff_packet>",
                )
                await until(lambda: sup.part_index == part + 1 and sent[-1]["type"] == "spawn_pty")
                assert sup.auto_used == part and sup.manual == 0
                assert sent[-1]["seamless_swap"] and "continue task" in str(sent[-1]["args"])
                packet = sup.store.load_handoff_for_part(part)
                assert not packet.synthesized and packet.next_actions == "verify changes"
                archived = sup.store.load_state()["parts"][part - 1]
                assert archived["user_turns"] == 2 and archived["auto_user_turns"] == part
            assert not sup._has_auto_budget()
            assert sup.store.load_state()["desktop_manual"] == {"1": 1}

    asyncio.run(run())


def test_missing_log_never_counts_as_confirmed_turn(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup)
            t.api_calls = AT.soft_calls
            await until(lambda: sent[-1]["type"] == "submit_pty_prompt")
            t.api_calls += 1
            t.last_activity_ts = time.time() - 10
            await until(lambda: sup.handoff_blocked)
            assert sup.part_index == 1 and sup.auto_used == 0 and sup._logged_turns() == 1
            assert sup.store.load_handoff_for_part(1).synthesized
            assert not sup._auto_ready() and len(sent) == 2

    asyncio.run(run())


def test_limit_fallback_is_local_and_preserves_terminal(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup, count=106)
            t.api_calls = 102
            sup.proxy._record_error(400, "当前会话已达 130 轮上限，请新开会话继续")
            await sup._push_hud_state()
            assert sup.task["limitReached"] and sup.task["attention"]
            assert "已保存" in sup.task["notice"]
            assert sup.store.load_handoff_for_part(1).status == "error_recovery"
            assert len(sent) == 1 and sup.part_index == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["loop", "permission", "failed", "paused", "budget", "activity", "emergency"]
)
def test_automatic_card_guards(tmp_path, field):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup, count=15 if field == "activity" else 16)
            t.api_calls = AT.no_extra_call_calls if field == "emergency" else AT.soft_calls
            if field == "failed":
                sup.task["state"] = "failed"
            elif field == "paused":
                sup.auto_enabled = False
            elif field == "budget":
                sup.auto_used = 2
            elif field in ("loop", "permission"):
                sup.task[field] = True
            await asyncio.sleep(0.65)
            assert len(sent) == 1 and not sup._second_turn_sent and sup.part_index == 1

    asyncio.run(run())


def test_changed_conditions_while_waiting(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup)
            t.api_calls = AT.soft_calls
            t.in_flight = 1
            t.last_response_has_tool_call = True
            await until(lambda: sup._pending_safe_stop is not None)
            sup.task["permission"] = True
            t.in_flight = 0
            sup._on_proxy_telemetry(t)
            await asyncio.sleep(.1)
            assert len(sent) == 1 and not sup._closing_interrupt_in_progress

    asyncio.run(run())


def test_request_started_during_settle_does_not_archive(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup)
            t.api_calls = 50
            job = asyncio.create_task(
                sup._rollover_native_part(reason="manual", is_auto=False, settle_delay=.2)
            )
            await until(lambda: sup._rolling_lock.locked())
            t.in_flight = 1
            await job
            assert sup.part_index == 1 and len(sent) == 1
            assert sup._pending_safe_stop == ("manual", False, True)

    asyncio.run(run())


def test_request_is_not_the_fallback_goal(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            t = first_turn(sup)
            t.api_calls = AT.soft_calls
            await until(lambda: sent[-1]["type"] == "submit_pty_prompt")
            finish(sup, t, sent[-1]["text"], "no structured packet")
            await until(lambda: sup.part_index == 2)
            card = sup.store.load_handoff_for_part(1)
            assert card.synthesized and card.goal == "continue work"

    asyncio.run(run())


def test_cache_hud_tracks_last_input_and_resets_with_part(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, _):
            await sup._push_hud_state()
            assert sup.task["cachedTokens"] is None and sup.task["cacheRate"] is None
            sup.proxy._record_usage(input_tokens=2000, cached_tokens=0, output_tokens=12)
            await sup._push_hud_state()
            assert sup.task["cachedTokens"] == 0 and sup.task["cacheRate"] == 0
            sup.proxy._record_usage(input_tokens=98000, cached_tokens=92000, output_tokens=300)
            await sup._push_hud_state()
            assert sup.task["tokens"] == 98000 and sup.task["cachedTokens"] == 92000
            assert sup.task["cacheRate"] == 0.92
            sup.proxy.reset_part_telemetry()
            await sup._push_hud_state()
            assert sup.task["cachedTokens"] is None and sup.task["cacheRate"] is None

    asyncio.run(run())


def rollout(sup, tid, **fields):
    path = sup._engine_home / "sessions" / f"rollout-{tid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = dict(id=tid, cwd=str(sup.cwd), source="cli", thread_source="user") | fields
    path.write_text(json.dumps(dict(type="session_meta", payload=meta)) + "\n", encoding="utf8")
    return path


def test_late_main_id_replaces_unverified_candidate_only(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            transient, main, other, child = (str(uuid.uuid4()) for _ in range(4))
            rollout(sup, other)
            rollout(sup, child, source={"subagent": "review"})
            proxy = sup.proxy
            proxy._maybe_scrub_ws_text(json.dumps(dict(type="response.cancel", prompt_cache_key=other)))
            title = dict(type="response.create", input=[dict(role="user", content="Generate a concise, single-line task title")])
            proxy._maybe_scrub_ws_text(json.dumps(title), {"session_id": other})
            assert not proxy.telemetry.observed_thread_ids
            proxy._observe_thread_identity(headers={"session_id": transient})
            proxy._observe_thread_identity(payload={"prompt_cache_key": child})
            proxy.telemetry.api_calls = AT.soft_calls
            assert sup._sync_native_jsonl_metadata() == (None, [])
            await sup._push_hud_state()
            assert not sup.native_thread_id and not sup.task["turnProgress"]["logged"]
            assert "尚未匹配" in sup.task["notice"] and not sup._auto_ready()
            proxy._maybe_scrub_ws_text(json.dumps(dict(type="response.create", prompt_cache_key=main)),
                                       {"session_id": transient})
            assert sup._sync_native_jsonl_metadata() == (None, [])
            path = rollout(sup, main)
            assert sup._sync_native_jsonl_metadata()[0] == main
            proxy._observe_thread_identity(headers={"session_id": other})
            assert sup._sync_native_jsonl_metadata()[0] == main
            assert sup._bound_jsonl_path == path
            proxy.reset_part_telemetry()
            assert not proxy.telemetry.observed_thread_ids
            assert proxy.telemetry.observed_thread_id is None

    asyncio.run(run())


def test_transient_id_recovers_own_rollout_and_hands_off_at_the_token_limit(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            transient, main, other, old, child, wrong = (str(uuid.uuid4()) for _ in range(6))
            sup.proxy._observe_thread_identity(headers={"session_id": transient})
            path = rollout(sup, main)
            rollout(sup, other)
            rollout(sup, wrong, cwd=str(tmp_path / "elsewhere"))
            rollout(sup, child, thread_source="subagent")
            sup._pre_spawn_jsonls.add(str(rollout(sup, old).absolute()).lower())
            with path.open("a", encoding="utf8") as f:
                for role in ("user", "assistant"):
                    f.write(json.dumps(dict(type="response_item", payload=dict(role=role, content="work"))) + "\n")
                f.write((json.dumps(dict(type="response_item", payload=dict(type="function_call", name="check"))) + "\n") * 15)
            assert sup._sync_native_jsonl_metadata() == (None, [])
            db = sqlite3.connect(sup._engine_home / "logs_2.sqlite")
            try:
                db.execute("CREATE TABLE logs(thread_id TEXT, process_uuid TEXT)")
                db.executemany("INSERT INTO logs VALUES (?, ?)", [(tid, "pid:1:A") for tid in
                               (transient, main, old, child, wrong, other)])
                db.commit()
                assert sup._sync_native_jsonl_metadata() == (None, [])  # Two possible mains.
                db.execute("UPDATE logs SET process_uuid='pid:1:B' WHERE thread_id=?", (other,))
                db.commit()
                assert sup._sync_native_jsonl_metadata()[0] == main
            finally:
                db.close()
            t = sup.proxy.telemetry
            t.api_calls, t.last_input_tokens = 34, AT.soft_tokens
            t.last_status_code, t.last_activity_ts = 200, time.time() - 10
            await until(lambda: sent[-1]["type"] == "submit_pty_prompt")
            assert sup.task["turnProgress"]["total"] == 16 and sup._logged_turns() == 1
            assert "<handoff_packet>" in sent[-1]["text"]
            finish(sup, t, sent[-1]["text"],
                   "<handoff_packet><opening_line>continue task</opening_line>"
                   "<goal>task</goal><next_actions>verify changes</next_actions></handoff_packet>")
            await until(lambda: sup.part_index == 2 and sent[-1]["type"] == "spawn_pty")
            assert sup.store.load_state()["parts"][0]["thread_id"] == main
            assert not sup.proxy.telemetry.observed_thread_ids and not sup.native_thread_id
            assert sup.manual == 0 and sup.auto_used == 1

    asyncio.run(run())
