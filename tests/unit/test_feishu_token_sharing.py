"""飞书应用令牌过期时同时来了几个请求：只向平台取一次，大家用同一枚。"""

from __future__ import annotations

import asyncio

import httpx

from coreman.core.platforms.feishu import BASE_URL, FeishuClient


async def test_requests_arriving_together_share_one_token() -> None:
    fetched = 0
    asked, release = asyncio.Event(), asyncio.Event()

    async def platform(_: httpx.Request) -> httpx.Response:
        nonlocal fetched
        fetched += 1
        token = f"t-{fetched}"
        asked.set()
        await release.wait()
        return httpx.Response(200, json={"code": 0, "tenant_access_token": token, "expire": 7200})

    async with (
        asyncio.timeout(10),
        httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(platform)) as http,
    ):
        client = FeishuClient("cli_test", "synthetic-secret", http=http)
        waiting = [asyncio.create_task(client.get_token()) for _ in range(5)]
        await asked.wait()
        # 第一次还没取回来时，其余几个都已经来要过了。
        for _ in range(20):
            await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*waiting) == ["t-1"] * 5
    assert fetched == 1
