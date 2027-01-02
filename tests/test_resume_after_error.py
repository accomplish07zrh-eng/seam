"""A task whose CLI gave up on a transient upstream failure can still be steered."""

import asyncio
import time

import pytest

from seam import desktop
from test_desktop_handoff import lane


def failed(sup, status=429):
    tel = sup.proxy.telemetry
    tel.last_status_code = status
    tel.last_response_has_tool_call = True
    tel.last_activity_ts = time.time()
    sup.task.update(pid=101, state="error", inFlight=False, part=1)
    return tel


def run_lane(tmp_path, body):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            b = desktop.Broker(tmp_path)
            t = sup.task
            b.tasks[t["id"]] = t
            b.supervisors[t["id"]] = sup

            async def accept(tid, **msg):
                sent.append(msg)
                b.control.receipts[msg["token"]].set_result(True)

            sup.send = accept

            async def call(kind, **fields):
                return await b.control.execute("cli", "CLI · test", dict(type=kind, id=t["id"], **fields))

            try:
                await body(b, t, sup, sent, call)
            finally:
                b.tasks.clear()
                b.supervisors.clear()
                await b.close()

    asyncio.run(run())


@pytest.mark.parametrize("status", [429, 503])
def test_steer_resumes_once_the_cli_stops_retrying(tmp_path, status):
    async def body(b, t, sup, sent, call):
        tel = failed(sup, status)

        def prompts():
            return [m["text"] for m in sent if m["type"] == "submit_pty_prompt"]

        await call("steer", text="continue")
        await b.control.deliver(t)
        assert not prompts(), "the CLI may still be retrying"
        tel.last_activity_ts -= 60
        tel.retry_after = time.time() + 30
        await b.control.deliver(t)
        assert not prompts(), "Retry-After has not passed"
        tel.retry_after = 0
        await b.control.deliver(t)
        await b.control.deliver(t)
        assert prompts() == ["continue"]

    run_lane(tmp_path, body)


@pytest.mark.parametrize("change", ["auth", "limit", "in_flight", "monitor"])
def test_other_errors_still_need_attention(tmp_path, change):
    async def body(b, t, sup, sent, call):
        tel = failed(sup, 401 if change == "auth" else 429)
        if change == "limit":
            tel.last_limit_reason = "context"
        if change == "in_flight":
            tel.in_flight = 1
        if change == "monitor":
            t["monitorError"] = True
        for op in ("steer", "submit"):
            with pytest.raises(ValueError):
                await call(op, text="continue")

    run_lane(tmp_path, body)


@pytest.mark.parametrize("op", ["steer", "submit"])
def test_review_comments_reach_a_delivered_lane(tmp_path, op):
    async def body(b, t, sup, sent, call):
        tel = sup.proxy.telemetry
        tel.last_status_code = 200
        tel.last_response_has_tool_call = False
        tel.last_activity_ts = time.time() - 60
        t.update(pid=101, state="completed", inFlight=False, part=1)
        sup._part_confirmed_complete = True
        t["plan"] = {"strict": True}
        with pytest.raises(ValueError):
            await call(op, text="merge main and rerun the tests")
        t["plan"] = {}
        await call(op, text="merge main and rerun the tests")
        await b.control.deliver(t)
        assert [m["text"] for m in sent if m["type"] == "submit_pty_prompt"] == ["merge main and rerun the tests"]
        assert not sup._part_confirmed_complete

    run_lane(tmp_path, body)
