"""企微网关按线上的方式启动：不传任何参数的入口、默认连到哪里、多久算断线。

别的用例都自己传了缩短的时限和本地地址，默认值写错它们看不出来。
"""

import asyncio
import signal
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import ProcessInstance
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_wecom import ws_client
from coreman.runtime.gateway_wecom.runner import BotInfo, BotRunner
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _wait
from tests.integration.test_ws_client import _client

ROOT = Path(__file__).resolve().parents[2]
# 等同 `python -m coreman.runtime.gateway_wecom`，只把健康检查端口换成空闲端口。
LAUNCH = """
import runpy
from coreman.runtime import base
base.HEALTH_PORTS = dict.fromkeys(base.HEALTH_PORTS, 0)
runpy.run_module("coreman.runtime.gateway_wecom", run_name="__main__")
"""


async def test_the_gateway_process_starts_works_and_stops_on_a_signal(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    output = tmp_path / "gateway.log"

    async def instance() -> ProcessInstance | None:
        async with make_session_factory(db_engine)() as s:
            return (await s.execute(select(ProcessInstance))).scalar_one_or_none()

    with output.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", LAUNCH, cwd=ROOT, stdout=log, stderr=log
        )
    try:
        for _ in range(600):
            row = await instance()
            # 登记之后心跳又动过：后台循环真的跑起来了，不只是进程还在。
            if row is not None and row.heartbeat_at > row.started_at:
                break
            assert process.returncode is None, output.read_text()[-2000:]
            await asyncio.sleep(0.05)
        else:
            raise AssertionError(f"网关没有开始工作：{output.read_text()[-2000:]}")
        assert row.service == "gateway-wecom" and row.stopped_at is None

        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 30) == 0, output.read_text()[-2000:]
        stopped = await instance()
        assert stopped is not None and stopped.stopped_at is not None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_the_default_connection_settings_are_the_documented_ones(
    runtime_settings, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """不传参数时连官方地址，时限与部署文档写的一致。"""
    dialed: list[tuple[str, Any]] = []

    def unreachable(url: str, **options: Any) -> Any:
        dialed.append((url, options.get("ping_interval", "library default")))
        raise OSError("network is unreachable")

    monkeypatch.setattr(ws_client, "ws_connect", unreachable)
    service = GatewayWecomService()
    bot = BotInfo(
        id=uuid.uuid4(),
        bot_key="demo-bot",
        name="demo-bot",
        welcome_message=None,
        wecom_bot_id="bot1",
        secret="sec",
        credentials_fingerprint="",
    )
    client = BotRunner(service, bot, 1).ws
    client.on_state = None  # 这里不看租约上的连接状态
    try:
        await client.start()
        await _wait(lambda: bool(dialed), timeout=15)
        # 心跳用平台约定的 ping 帧；库自带的那套要关掉。机器忙时可能已经重拨过，所以不数次数。
        assert set(dialed) == {("wss://openws.work.weixin.qq.com", None)}
    finally:
        await client.stop()
        await service._engine.dispose()

    assert service.port == 9101  # 容器健康检查探的就是这个端口
    # 心跳超过 30 秒没更新，别的网关就来接管：两种心跳都得在这段时间里够跳两次以上。
    assert (service._lease_interval, service.heartbeat_seconds) == (5, 10)
    assert service._stop_grace == 120  # 与 compose 的停止宽限一致，再长会被强杀
    config = client.config
    # 90 秒没收到任何帧才算断线；这段时间里要够发两次以上心跳，否则好好的连接也会被反复掐断。
    assert (config.idle_timeout, config.ping_interval, config.watchdog_interval) == (90, 30, 15)
    assert (config.reconnect_base, config.reconnect_max) == (2, 60)
    assert (config.kick_limit, config.kick_window) == (10, 300)
    assert (config.subscribe_timeout, config.close_timeout) == (10, 10)


async def test_the_connection_does_not_go_through_an_environment_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """机器或集群给别的程序配了代理变量：到企业微信的长连接不受影响，照样直连。"""
    through_proxy: list[bytes] = []

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        through_proxy.append(await reader.readline())
        writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    for name in ("ws_proxy", "wss_proxy", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, address)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)

    fake = FakeWeComWs(accepted={"bot1": "sec"})
    client, _, _ = await _client(await fake.start(), fake, subscribe_timeout=10, idle_timeout=60)
    try:
        await client.start()
        await _wait(lambda: client.state == "subscribed" or bool(through_proxy), timeout=15)
        assert through_proxy == [] and client.state == "subscribed"
    finally:
        await client.stop()
        await fake.stop()
        server.close()
        await server.wait_closed()
