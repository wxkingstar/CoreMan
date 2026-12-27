"""节点失联后停下手上的调用，线路恢复时要如实告诉平台：平台不知道，提问的人就只能干等到读超时。"""

import asyncio
import json
import time

import httpx

import runtime_daemon.daemon as module
from tests.unit.runtime_daemon_support import make_daemon


class Clock:
    """守护进程看到的时钟：只有用例拨它才走。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


async def check_lease(node, *turns: asyncio.Task) -> None:
    """让看护核对一次控制租约，等它停下 `turns`。"""
    watcher = asyncio.create_task(node.watch_control_lease())
    await asyncio.sleep(0)  # 它一开始就核对一次
    if turns:
        await asyncio.wait(turns, timeout=10)
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)


async def test_given_up_calls_are_remembered_for_as_long_as_the_outage_lasts(tmp_path, monkeypatch):
    """断线期间看护隔一会儿就核对一次，后面几次手上已经空了：不能因此把放弃过的忘掉。"""
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)
    node = make_daemon(tmp_path, max_concurrent=2)
    polls: list[dict] = []

    async def never_done(command: dict) -> None:
        await asyncio.Event().wait()

    def platform(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runtime/poll"
        polls.append(json.loads(request.content))
        commands = [{"id": "chat-1"}, {"id": "chat-2"}] if len(polls) == 1 else []
        data = {"commands": commands, "cancelled": [], "protocol": 2}
        return httpx.Response(200, json={"code": 0, "data": data})

    monkeypatch.setattr(node, "execute", never_done)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform), base_url="https://coreman.example"
    ) as node.http:
        try:
            await node.poll_once()
            turns = list(node.tasks.values())
            clock.now += module.CONTROL_LEASE_SECONDS
            await check_lease(node, *turns)
            assert len(turns) == 2 and all(turn.cancelled() for turn in turns)
            for _ in range(2):
                clock.now += 1
                await check_lease(node)
            await node.poll_once()
        finally:
            await node.cancel_all()
    assert (polls[-1]["running"], sorted(polls[-1]["abandoned"])) == ([], ["chat-1", "chat-2"])
