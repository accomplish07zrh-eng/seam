"""Delegated delivery using native logs, the desktop supervisor and local control."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from seam import desktop, shared, workflow
from tests.test_desktop_handoff import first_turn, lane, record


@asynccontextmanager
async def delegated(home, *, count=15, strict=False):
    home.mkdir(exist_ok=True)
    async with lane(home) as (sup, sent):
        broker = desktop.Broker(home)
        task = sup.task
        tid = task["id"]
        task.update(pid=123, revision=1)
        task["plan"].update(assigned=True, finish=True, turnReview=True, strict=strict, ref="build/api")
        broker.tasks[tid] = task
        broker.supervisors[tid] = sup
        broker.control.runs.registry["build"] = dict(lanes={"api": tid}, batch=None)

        async def call(op, **kwargs):
            return await broker.control.execute("mcp", "QA", dict(type=op, id="build/api", **kwargs))

        async def receipt(tid, **msg):
            sent.append(msg)
            broker.control.receipts[msg["token"]].set_result(True)

        sup.send = receipt
        try:
            tel = first_turn(sup, manual=False, count=1)
            tel.api_calls = 42
            with sup._bound_jsonl_path.open("a", encoding="utf8") as f:
                for _ in range(count - 2):
                    f.write(json.dumps(dict(type="response_item", payload=dict(type="function_call", name="check"))) + "\n")
            record(sup, "assistant", "verified\n<seam_done/>")
            await sup._push_hud_state()
            yield broker, sup, sent, call
        finally:
            broker.tasks.clear()
            broker.supervisors.clear()
            await broker.close()


def test_short_part_wakes_controller_and_accepts_real_follow_up(tmp_path):
    async def run():
        async with delegated(tmp_path) as (broker, sup, sent, call):
            task = sup.task
            report = await call("status")
            row = report["tasks"][0]
            assert report["state"] == "attention" and report["done"] == 0
            assert row["issue"] == "turn_review" and row["calls"] == 42
            assert row["turnProgress"] == dict(total=15, remaining=1, target=16, enabled=True, logged=True)
            assert (await call("get"))["turnProgress"] == row["turnProgress"]
            assert row["replies"] == 2 and row["tools"] == 13 and row["manual"] == 0
            assert not broker.delivered(task) and len(sent) == 1
            watch = await call("watch")
            w = broker.control.watches
            assert watch["state"] == "waiting"
            for key in w.since:
                w.since[key] -= 4
            w.tick()
            issue = w.rows[watch["watch"]]["issues"][0]
            assert issue["reason"] == "turn_review" and issue["turnProgress"]["remaining"] == 1
            await call("steer", text="Check that cancellation preserves the working tree.", part=1, revision=1)
            await broker.control.deliver(task)
            assert not task["turnReviewPending"] and len(sent) == 2 and task["agentTurns"] == 1
            await sup._push_hud_state()
            assert not task["turnReviewPending"] and not broker.delivered(task)
            second = await call("watch")
            assert second["watch"] != watch["watch"]
            record(sup, "user", "Check that cancellation preserves the working tree.")
            record(sup, "assistant", "Verified cancellation.\n<seam_done/>")
            sup._sync_native_jsonl_metadata()
            await sup._push_hud_state()
            w.tick()
            assert w.rows[second["watch"]]["state"] == "completed"
            result = (await call("result"))["tasks"][0]
            assert result["turnProgress"]["total"] == 16 and result["manual"] == 0
            assert result["users"] == 2 and result["state"] == "completed"
            assert broker.result_row(task, "completed")["turnProgress"] == result["turnProgress"]

    asyncio.run(run())


@pytest.mark.parametrize("strict", [False, True])
def test_controller_accepts_reviewed_short_delivery_without_fake_activity(tmp_path, strict):
    async def run():
        async with delegated(tmp_path, count=3, strict=strict) as (broker, sup, sent, call):
            task = sup.task
            assert task["turnReviewPending"] and not task.get("checkState")
            with pytest.raises(ValueError):
                await call("accept_short", part=2, revision=1)
            with pytest.raises(ValueError):
                await call("accept_short")
            sup.proxy.telemetry.in_flight = 1
            with pytest.raises(ValueError):
                await call("accept_short", part=1, revision=1)
            sup.proxy.telemetry.in_flight = 0
            await sup._push_hud_state()
            await call("accept_short", part=1, revision=1)
            assert task["turnProgress"]["total"] == 3 and not task["turnReviewPending"]
            assert task["manual"] == 0 and len(sent) == 1
            assert broker.control.activity.rows[-1]["op"] == "accept_short"
            if strict:
                assert task["checkState"] == "requested" and not broker.delivered(task)
            else:
                assert broker.delivered(task)

    asyncio.run(run())


def test_at_target_and_explicit_opt_out(tmp_path):
    async def run():
        async with delegated(tmp_path / "full", count=16) as (b, sup, sent, call):
            assert b.delivered(sup.task) and not sup.task["turnReviewPending"]
        async with delegated(tmp_path / "small", count=4) as (b, sup, sent, call):
            sup.task["plan"]["turnReview"] = False
            await sup._push_hud_state()
            assert b.delivered(sup.task) and not sup.task["turnProgress"]["enabled"]
        assert "16" in workflow.instructions({"turnReview": True})
        assert "accept_short" in shared.schema()["tools"]

    asyncio.run(run())
