"""gateway-wecom 进程：租约、连接、入站、推送、排空。

进程内五条后台协程，各管一件事：

| 协程 | 节奏 | 职责 |
| --- | --- | --- |
| `_lease_loop` | `lease_interval` 或 `lease_changed` | 认领、心跳、排空、丢了租约就断连 |
| `_instance_loop` | `heartbeat_seconds` | 实例心跳；被要求排空就顺序排空并退出 |
| `_stream_loop` | `stream_updated` 或 `poll_interval` | 推 `task_streams` 的增量 |
| `_outbox_loop` | `outbox_added` 或 `poll_interval` | 发 `outbox` 的主动消息 |
| `_config_loop` | `config_changed` | bots 行变化：热更新 / 重连 / 停用；漏掉的由租约扫描补 |

每个 bot 一个 `BotRunner`（一条 WS）。同一个 bot 只能被一个实例持有，靠 `bot_leases` 抢占；
租约规则在 `gateway_common.lease_loop.LeaseCoordinator`，这里只实现「起连接 / 断连接 / 排空」
几个钩子。排空严格按 ①–⑤ 的顺序做，让新实例接手时用户最多感觉到 2–5 秒的停顿。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman import __version__
from coreman.core.bus import instances, outbox, streams
from coreman.core.bus.notify import Listener, asyncpg_dsn
from coreman.core.config import get_settings
from coreman.core.db.models import Bot, BotLease
from coreman.core.db.session import make_engine, make_session_factory
from coreman.runtime.base import HEALTH_PORTS, Service
from coreman.runtime.gateway_common import drain as drain_pacing
from coreman.runtime.gateway_common.lease_loop import LeaseCoordinator
from coreman.runtime.gateway_wecom.runner import BotInfo, BotRunner, bot_info, load_bot_info
from coreman.runtime.gateway_wecom.ws_client import DEFAULT_WS_CONFIG, WsConfig

PLATFORM = "wecom"
CHANNELS = ("stream_updated", "outbox_added", "lease_changed", "config_changed")
# 批与批间隔 3 秒：同时断一片连接会把下游的重连全挤在一个瞬间；
# 每批几个按剩余时间动态算，见 `gateway_common.drain`。
DRAIN_GAP_SECONDS = drain_pacing.DRAIN_GAP_SECONDS
# 踢线熔断后多久才允许重新认领这个 bot。
KICK_COOLDOWN_SECONDS = 30.0
# 退出前等在途推送 / 出站收尾的上限（回执超时是 10 秒，留一点余量）。
INFLIGHT_SETTLE_SECONDS = 15.0

# 兜底轮询的批量探测：给一批持有的 bot，返回其中真有活要干的那些。
Probe = Callable[[AsyncSession, Sequence[uuid.UUID]], Awaitable[set[uuid.UUID]]]


def _as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


class GatewayWecomService(Service):
    """企微网关进程。

    Attributes:
        runners: 本实例当前持有连接的 bot
        ready: 后台协程都起来了（测试与健康检查看它）
        lease_loop: 租约扫描（认领 / 续期 / 排空 / 孤儿回收）
    """

    def __init__(
        self,
        *,
        port: int = HEALTH_PORTS["gateway-wecom"],
        lease_interval: float = 5.0,
        heartbeat_seconds: float = 10.0,
        poll_interval: float = 1.0,
        ws_config: WsConfig = DEFAULT_WS_CONFIG,
        stop_grace_seconds: float = 120.0,
    ) -> None:
        super().__init__(
            "gateway-wecom",
            port=port,
            heartbeat_seconds=heartbeat_seconds,
            log_heartbeat_seconds=30.0,
        )
        self.ws_config = ws_config
        self.ready = False
        self.runners: dict[uuid.UUID, BotRunner] = {}
        self._lease_interval = lease_interval
        self._poll = poll_interval
        self._stop_grace = stop_grace_seconds
        # 依赖都是纯构造（不连库、不要事件循环），放 __init__ 里 on_shutdown 才不必处处判空。
        settings = get_settings()
        self._engine = make_engine(settings.database_url)
        self.factory: async_sessionmaker[AsyncSession] = make_session_factory(self._engine)
        self._cipher = settings.build_cipher()
        self._listener = Listener(asyncpg_dsn(settings.database_url), CHANNELS)
        self.lease_loop = LeaseCoordinator(
            platform=PLATFORM,
            instance_id=lambda: self.instance_id,
            factory=self.factory,
            hooks=self,
            connect_retry_seconds=lease_interval,
        )
        # 踢线熔断了的 bot：下一轮扫描把它们的租约交还出去（冷却由 lease_loop 管）。
        self._fused: set[uuid.UUID] = set()
        self._bg: list[asyncio.Task[None]] = []
        # (推送 / 出站, bot) → 这个 bot 正在跑的那一趟；见 `_dispatch`。
        self._inflight: dict[tuple[str, uuid.UUID], asyncio.Task[None]] = {}

    @property
    def draining(self) -> bool:
        """已被要求排空：不再认领新的 bot。"""
        return self.lease_loop.draining

    @draining.setter
    def draining(self, value: bool) -> None:
        self.lease_loop.draining = value

    @property
    def _draining(self) -> set[uuid.UUID]:
        """正在排空中的 bot：它们暂时「持有租约却没有 runner」，租约扫描必须放着不管。"""
        return self.lease_loop.busy

    # ---- 生命周期 ---------------------------------------------------------

    async def on_start(self) -> None:
        try:
            await self._start()
        except Exception:
            # on_start 抛出时基类不会走 on_shutdown，监听连接和连接池得自己收干净再往上抛。
            await self._listener.stop()
            await self._engine.dispose()
            raise

    async def _start(self) -> None:
        await self._listener.start()
        async with self.factory() as session:
            await instances.register(
                session,
                instance_id=self.instance_id,
                service=self.name,
                version=__version__,
                capacity=None,
            )
            await session.commit()
        self._bg = [
            self._spawn_background(name, coro)
            for name, coro in (
                ("gateway-lease", self._lease_loop()),
                ("gateway-instance", self._instance_loop()),
                ("gateway-stream", self._stream_loop()),
                ("gateway-outbox", self._outbox_loop()),
                ("gateway-config", self._config_loop()),
            )
        ]
        self.ready = True

    async def on_shutdown(self) -> None:
        # 宽限从收到停机信号算起（compose stop_grace_period 同值）：等在途推送的时间也要算进去。
        deadline = time.monotonic() + drain_pacing.shutdown_budget(self._stop_grace)
        self.draining = True
        self.ready = False
        # 先停循环再排空：否则租约扫描会在排空的间隙里把刚放手的 bot 又认领回来。
        for job in self._bg:
            job.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self._settle_inflight()
        await self._drain_all(deadline)
        try:
            async with self.factory() as session:
                await instances.mark_stopped(session, self.instance_id)
                await session.commit()
        except Exception:  # noqa: BLE001 退出路径上写不进去也只能记一笔
            self._log.exception("instance_mark_stopped_failed")
        await self._listener.stop()
        await self._engine.dispose()

    # ---- 排空 -------------------------------------------------------------

    async def _drain_all(self, deadline: float | None = None) -> None:
        """整实例排空：分批错开、批内并发，在 `deadline`（默认宽限期）前排完。"""
        if deadline is None:
            deadline = time.monotonic() + drain_pacing.shutdown_budget(self._stop_grace)
        left = await drain_pacing.drain_in_batches(
            list(self.runners), self.drain_bot, deadline=deadline, gap=DRAIN_GAP_SECONDS
        )
        if left:
            self._log.warning("drain_deadline_exceeded", left=len(left))

    async def drain_bot(self, bot_id: uuid.UUID) -> None:
        """单 bot 排空：① 停出站 ② 流补 finish ③ 关 WS ④ 释放租约 ⑤ 通知。

        同一个 bot 并发进来只排一次，扫描也不会趁排空的间隙提前交还租约
        （见 `LeaseCoordinator.drain`）。
        """
        await self.lease_loop.drain(bot_id)

    async def lease_drain(self, bot_id: uuid.UUID) -> None:
        """排空钩子。先把 runner 摘出 `self.runners`，推送 / 出站两条循环就不会再碰它；
        `runner.drain()` 里的锁负责等已经在途的那一次发送收尾。
        """
        runner = self.runners.pop(bot_id, None)
        if runner is None:
            # 没有 runner 可排空（并发已经收走了）：租约交给扫描的「持有却没连接」分支去还，
            # 那里拿得到行上的代次。
            return
        try:
            await runner.drain()  # ①②
        except Exception:  # noqa: BLE001 排空不能因为一条流推不动就卡住
            self._log.exception("drain_streams_failed", bot_key=runner.bot.bot_key)
        await runner.stop()  # ③
        # ④ 释放租约；⑤ lease_changed 通知在 release 里同事务发出
        await self.lease_loop.release(bot_id, runner.generation)
        self._log.info("bot_drained", bot_id=str(bot_id), generation=runner.generation)

    def note_fused(self, bot_id: uuid.UUID) -> None:
        """WS 踢线熔断：冷却期内不再认领，下一轮扫描把它交还出去。"""
        self._fused.add(bot_id)
        self.lease_loop.cool_down(bot_id, KICK_COOLDOWN_SECONDS)

    async def _release_fused(self, bot_id: uuid.UUID) -> None:
        self._fused.discard(bot_id)
        runner = self.runners.pop(bot_id, None)
        if runner is None:
            return
        await runner.stop()
        # 释放时就把状态落成 kicked（不能释放完再补写：那一行已经不归本实例，
        # set_state 的持有者守卫会挡掉），运维一眼看出是被抢连踢掉的。
        await self.lease_loop.release(bot_id, runner.generation, state="kicked")
        self._log.warning("lease_released_after_kick_fuse", bot_id=str(bot_id))

    # ---- 租约钩子 ---------------------------------------------------------

    def lease_connected(self) -> Collection[uuid.UUID]:
        return self.runners.keys()

    async def lease_connect(self, bot_id: uuid.UUID, generation: int) -> bool:
        async with self.factory() as session:
            info = await load_bot_info(session, self._cipher, bot_id)
        if info is None:
            return False
        await self._start_runner(info, generation)
        return True

    async def lease_orphaned(self, bot_id: uuid.UUID) -> None:
        """租约已经不在本实例名下（被别人抢走、或被巡检释放），连接却还开着：立刻断掉。

        **不释放租约**：那一行现在是别人的，释放它等于把新持有者踢下台。只收自己这一半——
        WS 一断，企微那边就只剩新持有者的连接，不会两个实例互踢到熔断为止；这条流与出站箱
        此后归新持有者管（它们各自的代次校验会挡掉本实例的残余动作）。
        """
        runner = self.runners.pop(bot_id, None)
        if runner is None:
            return
        self._log.warning("lease_lost", bot_key=runner.bot.bot_key, bot_id=str(bot_id))
        await runner.stop()

    async def lease_maintain(self, held: list[BotLease]) -> None:
        """核对配置：`config_changed` 会在 LISTEN 重连的窗口里丢，应用时也可能读库失败。

        换连接要等在途的推送收尾，不在扫描里等：扫描一卡住，全部租约的心跳都会过期。
        """
        async with self.factory() as session:
            rows = await session.scalars(select(Bot).where(Bot.id.in_([x.bot_id for x in held])))
            infos = {bot.id: bot_info(self._cipher, bot) for bot in rows}
        stale = [
            runner
            for bot_id, info in infos.items()
            if (runner := self.runners.get(bot_id)) is not None and runner.bot != info
        ]
        self._dispatch("bot_config", stale, lambda runner: self._apply_bot_change(runner.bot.id))

    # ---- 租约 -------------------------------------------------------------

    async def _lease_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._lease_round()
            except Exception:  # noqa: BLE001 库抖一下不能把认领循环打死
                self._log.exception("lease_loop_error")
            # 顺带取空 lease_changed 的队列（没人消费它会一直堆在 Listener 里）；
            # 别人释放租约时我们还能立刻醒过来接手。
            await self._listener.wait("lease_changed", timeout=self._lease_interval)

    async def _lease_round(self) -> None:
        for bot_id in list(self._fused):
            await self._release_fused(bot_id)
        await self.lease_loop.round()

    async def _start_runner(self, info: BotInfo, generation: int) -> None:
        runner = BotRunner(self, info, generation)
        self.runners[info.id] = runner
        await runner.start()
        self._log.info(
            "bot_runner_started",
            bot_key=info.bot_key,
            generation=generation,
            fingerprint=info.credentials_fingerprint,
        )

    # ---- 实例心跳 ---------------------------------------------------------

    async def _instance_loop(self) -> None:
        while not self._stop.is_set():
            try:
                async with self.factory() as session:
                    drain = await instances.heartbeat(
                        session, self.instance_id, running=len(self.runners)
                    )
                    await session.commit()
                if drain and not self.draining:
                    self.draining = True
                    self._log.info("instance_drain_requested", bots=len(self.runners))
                    await self._drain_all()
                    self.request_stop("drained")
                    return
            except Exception:  # noqa: BLE001 心跳失败下一轮再来
                self._log.exception("instance_heartbeat_failed")
            await asyncio.sleep(self.heartbeat_seconds)

    # ---- 推送 / 出站 / 配置 ------------------------------------------------

    async def _poll_targets(self, payloads: list[dict[str, Any]], probe: Probe) -> list[BotRunner]:
        """通知里点名的 bot 直接处理；没点名（兜底轮询）就先用一条批量查询挑出真有活的 bot。

        兜底轮询每秒一次，逐 bot 去查的话空闲时 N 个 bot 就是每秒 N 个事务。
        """
        named = {u for p in payloads if (u := _as_uuid(p.get("bot_id"))) is not None}
        if not named:
            held = list(self.runners)
            if not held:
                return []
            async with self.factory() as session:
                named = await probe(session, held)
        return [r for bot_id in named if (r := self.runners.get(bot_id))]

    def _dispatch(
        self, kind: str, runners: list[BotRunner], action: Callable[[BotRunner], Awaitable[None]]
    ) -> None:
        """每个 bot 各跑各的：一个半开连接等回执等满 10 秒，不再拖住同实例的其它 bot。

        同一个 bot 上一趟还没跑完（多半卡在等回执）就不再叠一趟——它的锁本来也会让新一趟
        排队；这期间漏看的增量由下一次兜底轮询补上。
        """
        self._inflight = {key: task for key, task in self._inflight.items() if not task.done()}
        for runner in runners:
            key = (kind, runner.bot.id)
            if key in self._inflight:
                continue
            self._inflight[key] = asyncio.create_task(
                self._run_one(kind, runner, action), name=f"gateway-{kind}-{runner.bot.bot_key}"
            )

    async def _run_one(
        self, kind: str, runner: BotRunner, action: Callable[[BotRunner], Awaitable[None]]
    ) -> None:
        try:
            await action(runner)
        except Exception:  # noqa: BLE001 一个 bot 推挂了不能带走其它 bot
            self._log.exception(f"{kind}_failed", bot_key=runner.bot.bot_key)

    async def _settle_inflight(self) -> None:
        """退出前等在途的推送 / 出站跑完（多半在等回执），超时的才取消。"""
        pending = [task for task in self._inflight.values() if not task.done()]
        if pending:
            _, stuck = await asyncio.wait(pending, timeout=INFLIGHT_SETTLE_SECONDS)
            for task in stuck:
                task.cancel()
            await asyncio.gather(*stuck, return_exceptions=True)
        self._inflight.clear()

    async def _stream_loop(self) -> None:
        while not self._stop.is_set():
            payloads = await self._listener.wait("stream_updated", timeout=self._poll)
            try:
                targets = await self._poll_targets(payloads, streams.bots_with_pending)
            except Exception:  # noqa: BLE001 库抖一下，下一轮再来
                self._log.exception("stream_poll_failed")
                continue
            self._dispatch("stream_push", targets, lambda runner: runner.pusher.push_pending())

    async def _outbox_loop(self) -> None:
        while not self._stop.is_set():
            payloads = await self._listener.wait("outbox_added", timeout=self._poll)
            try:
                targets = await self._poll_targets(payloads, outbox.bots_with_due)
            except Exception:  # noqa: BLE001 同上
                self._log.exception("outbox_poll_failed")
                continue
            self._dispatch("outbox_consume", targets, lambda runner: runner.outbox.consume())

    async def _config_loop(self) -> None:
        while not self._stop.is_set():
            for payload in await self._listener.wait("config_changed", timeout=self._poll):
                if payload.get("table") != "bots":
                    continue  # relay_servers / settings 与网关无关
                bot_id = _as_uuid(payload.get("id"))
                if bot_id is None:
                    continue
                try:
                    await self._apply_bot_change(bot_id)
                except Exception:  # noqa: BLE001 配置应用失败不能把循环打死
                    self._log.exception("bot_config_apply_failed", bot_id=str(bot_id))

    async def _apply_bot_change(self, bot_id: uuid.UUID) -> None:
        """bots 行变了：停用/删除→交还租约；凭证变→重连；其余字段原地更新，不断连。"""
        runner = self.runners.get(bot_id)
        if runner is None:
            return
        async with self.factory() as session:
            info = await load_bot_info(session, self._cipher, bot_id)
        if info is None:
            self._log.info("bot_disabled_or_gone", bot_key=runner.bot.bot_key)
            await self.drain_bot(bot_id)
            return
        if info.credentials_fingerprint != runner.bot.credentials_fingerprint:
            self._log.info(
                "bot_credentials_changed",
                bot_key=info.bot_key,
                fingerprint=info.credentials_fingerprint,
            )
            await runner.reconnect(info)
            return
        runner.bot = info
