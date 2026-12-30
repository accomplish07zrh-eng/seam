"""Local native-stream retries, including the desktop and shared Agent views."""

import asyncio
import time

import aiohttp
from aiohttp import web

from seam.control import Activity
from seam.isolation import SeamCredentials
from seam.wake import problem
from tests.test_desktop_handoff import lane, until
from tests.test_desktop_providers import serve


def test_native_retry_is_quiet_until_a_real_failure_or_stall(tmp_path):
    async def run():
        release = asyncio.Event()

        async def upstream(request):
            if request.path == "/v1/models":
                return web.Response(status=403)
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            async for msg in socket:
                if msg.json().get("attempt") == 1:
                    await socket.send_json(dict(type="response.failed", error={"message": "interrupted"}))
                else:
                    await release.wait()
                    await socket.send_json(dict(type="response.completed", response={"usage": {"input_tokens": 12}}))
            return socket

        async with serve(upstream) as url, lane(tmp_path) as (sup, sent), aiohttp.ClientSession() as client:
            proxy = sup.proxy
            proxy.creds = SeamCredentials(api_key="unit", upstream_url=url)
            t, task = proxy.telemetry, sup.task
            events = Activity(tmp_path)
            async with client.ws_connect(proxy.base_url + "/v1/responses") as ws:
                await ws.send_json(dict(type="response.create", attempt=1))
                assert (await ws.receive_json(timeout=3))["type"] == "response.failed"
                await sup._push_hud_state()
                assert task["state"] == "error" and task["streamError"] and not task["http"]
                assert problem(task, {}) == ("error", 60)
                events.observe({task["id"]: task})
                async with client.get(proxy.base_url + "/v1/models") as response:
                    assert response.status == 403
                assert t.consecutive_errors == 1 and t.stream_error
                await ws.send_json(dict(type="response.create", attempt=2))
                await until(lambda: task["state"] == "retrying")
                events.observe({task["id"]: task})
                assert events.rows[-1]["text"] == "重试中"
                assert task["inFlight"] and not task["attention"] and not problem(task, {})
                assert "正在等待新回复" in task["notice"]
                t.last_activity_ts = time.time() - 181
                await sup._push_hud_state()
                assert problem(task, {}) == ("attention", 45)
                release.set()
                assert (await ws.receive_json(timeout=3))["type"] == "response.completed"
                await sup._push_hud_state()
                assert task["state"] in ("idle", "running") and task["http"] == 200
                assert not task["inFlight"] and not task["streamError"] and not task["consecutiveErrors"]
                assert not problem(task, {}) and "HTTP" not in task["notice"]
                assert len(sent) == 1 and t.api_calls == 1

    asyncio.run(run())


def test_repeated_errors_auth_cooldown_and_overlapping_requests(tmp_path):
    async def run():
        async with lane(tmp_path) as (sup, sent):
            proxy = sup.proxy
            t, task = proxy.telemetry, sup.task
            for count in range(1, 4):
                proxy._begin_inference()
                proxy._record_error(503, "unavailable")
                await sup._push_hud_state()
                # Even with a response still draining, this is not yet a retry.
                assert task["state"] == "error" and task["consecutiveErrors"] == count
                t.in_flight -= 1
            proxy._begin_inference()
            await sup._push_hud_state()
            assert task["state"] == "retrying" and problem(task, {}) == ("error", 60)
            sup._cooldown_resume_at = time.time() + 60
            await sup._push_hud_state()
            assert task["state"] == "cooldown" and not problem(task, {})
            proxy._record_error(401, "auth")
            proxy._begin_inference()
            await sup._push_hud_state()
            assert task["state"] == "error" and problem(task, {}) == ("error", 5)
            assert len(sent) == 1

    asyncio.run(run())


def test_socket_disconnect_and_reconnect_without_usage(tmp_path):
    async def run():
        release = asyncio.Event()

        async def upstream(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            async for msg in socket:
                if msg.json()["attempt"] == 1:
                    await socket.close()
                    break
                await release.wait()
                await socket.send_json(dict(type="response.completed", response={}))
            return socket

        async with serve(upstream) as url, lane(tmp_path) as (sup, sent), aiohttp.ClientSession() as client:
            proxy = sup.proxy
            proxy.creds = SeamCredentials(api_key="unit", upstream_url=url)
            endpoint = proxy.base_url + "/v1/responses"
            async with client.ws_connect(endpoint) as first:
                await first.send_json(dict(type="response.create", attempt=1))
                await until(lambda: sup.task["state"] == "error")
                assert sup.task["streamError"] and not sup.task["inFlight"]
            async with client.ws_connect(endpoint) as old, client.ws_connect(endpoint) as new:
                await new.send_json(dict(type="response.create", attempt=2))
                await until(lambda: sup.task["state"] == "retrying")
                await old.close()
                await asyncio.sleep(.05)
                assert proxy.telemetry.in_flight == 1
                release.set()
                await new.receive_json(timeout=3)
                await until(lambda: sup.task["http"] == 200 and not sup.task["inFlight"])
                assert sup.task["consecutiveErrors"] == 0 and not sup.task["streamError"]
                assert len(sent) == 1 and proxy.telemetry.api_calls == 0

    asyncio.run(run())


def test_cancelled_window_does_not_stop_scheduler_or_other_windows(tmp_path):
    import json
    from seam.desktop import Broker

    async def run():
        broker = Broker(tmp_path)
        blocked = asyncio.Event()
        messages = asyncio.Queue()

        class Window:
            closed = False

            async def send_str(self, data):
                if self is slow:
                    await blocked.wait()
                    raise asyncio.CancelledError()
                await messages.put(json.loads(data)["tasks"][0]["state"])

            async def close(self):
                self.closed = True

        slow, fast = Window(), Window()
        task = dict(id="a", plan={}, title="lane", state="running")
        broker.tasks["a"] = task
        writers = []
        for ws in (slow, fast):
            queue = broker.state_queues[ws] = asyncio.Queue(maxsize=1)
            writers.append(asyncio.create_task(broker.send_state(ws, queue)))
        publisher = asyncio.create_task(broker.publish())
        try:
            for state in ("running", "retrying", "waiting"):
                task["state"] = state
                assert await asyncio.wait_for(messages.get(), 3) == state
            queue = broker.state_queues[slow]
            assert queue.qsize() == 1
            assert json.loads(queue.get_nowait()[0])["tasks"][0]["state"] == "waiting"
            blocked.set()
            await until(lambda: slow.closed)
            task["state"] = "completed"
            assert await asyncio.wait_for(messages.get(), 3) == "completed"
            assert broker.control.activity.states["a"][0] == "completed"
            assert not publisher.done()
        finally:
            for job in [publisher, *writers]:
                job.cancel()
            await asyncio.gather(publisher, *writers, return_exceptions=True)
            broker.tasks.clear()
            await broker.close()

    asyncio.run(run())
