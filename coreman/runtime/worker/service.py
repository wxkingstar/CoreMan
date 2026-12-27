"""worker 进程：认领任务、心跳、排空、把任务交给处理器。

进程内只有六个后台协程：两条车道各一个认领循环、一个入队通知分发循环、一个心跳循环、一个
取消循环、一个配置失效循环。任务本身跑在各自的 `asyncio.Task` 里，处理器崩了也只影响那一个
任务——`_run` 兜住所有异常并把失败写回 tasks / task_streams，绝不让服务退出。

唤醒有三条路：`tasks_queued` 通知、1 秒兜底轮询、以及「有任务跑完腾出槽位」的进程内事件。
第三条不能省：只靠前两条时，一个满载的 worker 要等到下一次兜底轮询才会补位。前后两条都落在
每条车道自己的事件上，认领循环只等它。
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from coreman import __version__
from coreman.core import session_states
from coreman.core.assistants import sealed
from coreman.core.bus import instances, streams, tasks
from coreman.core.bus.notify import RUNTIME_CALL_CHANNEL, Listener, asyncpg_dsn
from coreman.core.chat import chat_logs
from coreman.core.chat.chat_logs import ChatLogWriter
from coreman.core.chat.openuserid import OpenUseridResolver
from coreman.core.config import get_settings
from coreman.core.db import outage
from coreman.core.db.models import RelayServer, Task, TaskStream
from coreman.core.db.session import MAX_OVERFLOW, POOL_SIZE, make_engine, make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.logging import failure_fields
from coreman.core.relay.client import RelayClient
from coreman.core.runtime_nodes import transport as runtime_transport
from coreman.core.settings_schema import SETTING_DEFAULTS
from coreman.core.settings_store import SettingsStore
from coreman.core.wecom.media import MediaFetcher
from coreman.core.work_tasks import recover, wakeups
from coreman.runtime.base import HEALTH_PORTS, Service
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.replies import tell_asker

LANES = ("normal", "fast")
# 不占槽位的任务：后台阶段的观察任务只是挂着一条流，一挂就是几小时，算进槽位会把对话挤掉。
UNSLOTTED = frozenset({"background_watch"})
CHANNELS = ("tasks_queued", "task_cancel", "config_changed")
# 本进程连接池的总数（常驻 + 临时）按并发数定：任务大部分时间在等模型输出，只在落库的一瞬间占
# 连接，按每两个并发槽位一条算，另留几条给进程自己的循环（两条认领、心跳、取消、读设置和写对话
# 记录）。不小于其它进程用的默认大小；封顶是给同一个库上的 api、scheduler、网关和别的 worker
# 留余地：PostgreSQL 默认一共只有 100 条连接，并发调到几百也不能让 worker 把它占满。
POOL_RESERVED = 5
POOL_TOTAL_MIN = POOL_SIZE + MAX_OVERFLOW
POOL_TOTAL_MAX = 30


class TaskHandler(Protocol):
    """一种 task kind 的处理器。`run` 返回即视为处理完毕（含自己写 finish）。"""

    kind: str

    async def run(self, ctx: TaskContext) -> None: ...


def _crash_notice(code: str) -> str:
    """处理器崩了时给用户的说明：库连不上单独说，别的都是「平台处理出错」。"""
    return "task_db_unavailable" if code == outage.ERROR_CODE else "task_crashed"


def default_relay_client(relay: RelayServer) -> RelayClient:
    return RelayClient.for_relay(relay)


def pool_limits(max_concurrent: int) -> tuple[int, int]:
    """按并发数算本进程连接池的 (pool_size, max_overflow)，常驻与临时各一半。"""
    total = min(max(max_concurrent // 2 + POOL_RESERVED, POOL_TOTAL_MIN), POOL_TOTAL_MAX)
    return total // 2, total - total // 2


class WorkerService(Service):
    def __init__(
        self,
        *,
        port: int = HEALTH_PORTS["worker"],
        handlers: Mapping[str, TaskHandler] | None = None,
        poll_interval: float = 1.0,
        relay_client_factory: Callable[[RelayServer], RelayClient] | None = None,
        max_concurrent_override: int | None = None,
        fast_slots_override: int | None = None,
        heartbeat_seconds: float = 10.0,
        stop_grace_seconds: float = 7200.0,
        openuserid: OpenUseridResolver | None = None,
        media_fetcher: MediaFetcher | None = None,
    ) -> None:
        super().__init__(
            "worker", port=port, heartbeat_seconds=heartbeat_seconds, log_heartbeat_seconds=30.0
        )
        self._handlers: dict[str, TaskHandler] = dict(handlers or {})
        self._poll = poll_interval
        self._relay_factory = relay_client_factory or default_relay_client
        self._max_override = max_concurrent_override
        self._fast_override = fast_slots_override
        self._stop_grace = stop_grace_seconds
        self.ready = False
        self.draining = False
        # 依赖都是纯构造（不连库、不要事件循环），放在 __init__ 里 on_shutdown 才不必处处判空。
        settings = get_settings()
        self._public_base_url = settings.public_base_url
        self._cloud_proxy_ready = settings.cloud_proxy_ready
        self._session_store_ready = session_states.configured(settings)
        self._cloud_proxy_policy = settings.cloud_proxy_policy
        self._external_jwt_key = settings.external_jwt_key
        self._business_token_providers = settings.business_token_providers
        from coreman.core.chat.transcribe import from_settings as transcriber_from_settings

        self._transcriber = transcriber_from_settings(settings)
        from coreman.core.chat.handoff import from_settings as summarizer_from_settings

        self._handoff_summarizer = summarizer_from_settings(settings)
        from coreman.core.assistants.approvals import attachments

        self._tmp_store = attachments.store(settings)
        self._engine = make_engine(settings.database_url)
        self._factory = make_session_factory(self._engine)
        self._store = SettingsStore(self._factory)
        self._cipher = settings.build_cipher()
        self._chat_logs = ChatLogWriter(self._factory)
        # 这两个可注入（测试用假客户端）；没给就在 _start 里建默认的，全进程共享一份缓存/连接池。
        self._openuserid = openuserid
        self._media_fetcher = media_fetcher
        # 同一条 LISTEN 连接顺带接收运行时调用通知，反向通道不必再按固定间隔查库。
        self._listener = Listener(
            asyncpg_dsn(settings.database_url), (*CHANNELS, RUNTIME_CALL_CHANNEL)
        )
        self._running: dict[int, tuple[asyncio.Task[None], TaskContext]] = {}
        self._wake: dict[str, asyncio.Event] = {lane: asyncio.Event() for lane in LANES}
        self._bg: list[asyncio.Task[None]] = []

    # ---- 生命周期 ---------------------------------------------------------

    async def on_start(self) -> None:
        try:
            await self._start()
        except Exception:
            # on_start 抛出时基类不会走 on_shutdown，监听连接和连接池得自己收干净再往上抛。
            runtime_transport.configure(None)
            await self._listener.stop()
            await self._engine.dispose()
            raise

    async def _start(self) -> None:
        if self._openuserid is None:
            self._openuserid = OpenUseridResolver(self._factory, self._cipher)
        if self._media_fetcher is None:
            self._media_fetcher = MediaFetcher()
        await self._listener.start()
        # 先定池再把会话工厂交出去：换引擎时不能有别人正拿着旧引擎的连接。
        capacity = await self._max_concurrent()
        await self._size_pool(capacity)
        runtime_transport.configure(self._factory, self._listener)
        async with self._factory() as session:
            await instances.register(
                session,
                instance_id=self.instance_id,
                service="worker",
                version=__version__,
                capacity=capacity,
            )
            await session.commit()
        self._bg = [
            self._spawn_background(name, coro)
            for name, coro in (
                ("worker-claim-normal", self._claim_loop("normal")),
                ("worker-claim-fast", self._claim_loop("fast")),
                ("worker-queued", self._queued_loop()),
                ("worker-heartbeat", self._heartbeat_loop()),
                ("worker-cancel", self._cancel_loop()),
                ("worker-browser-receipts", self._browser_receipts_loop()),
                ("worker-config", self._config_loop()),
            )
        ]
        self.ready = True

    async def _size_pool(self, max_concurrent: int) -> None:
        """按并发数给连接池定大小，把实际用的大小写进启动日志。

        并发数存在库里，`__init__` 建引擎时还读不到，那里先按默认大小建；读到之后大小不一样就
        换一只。换的是会话工厂绑定的引擎：已经拿着工厂的依赖（设置、对话记录、解析器、运行时
        通道）跟着走，不用重建。只在启动时定一次：运行中改并发数，池要到下次启动才跟着变。
        """
        pool_size, max_overflow = pool_limits(max_concurrent)
        if (pool_size, max_overflow) != (POOL_SIZE, MAX_OVERFLOW):
            default = self._engine
            self._engine = make_engine(
                get_settings().database_url, pool_size=pool_size, max_overflow=max_overflow
            )
            self._factory.configure(bind=self._engine)
            await default.dispose()
        self._log.info(
            "db_pool_sized",
            pool_size=pool_size,
            max_overflow=max_overflow,
            max_concurrent_tasks=max_concurrent,
        )

    def _hand_over(self) -> None:
        """排空时让观察任务就地交接（建下一个、自己结束），不拖住退出。"""
        from coreman.runtime.worker.background_watch import DRAIN_REASON

        for _run, ctx in self._running.values():
            if ctx.task.kind in UNSLOTTED:
                ctx.request_cancel(DRAIN_REASON)

    async def on_shutdown(self) -> None:
        self.draining = True
        self.ready = False
        self._hand_over()
        deadline = time.monotonic() + self._stop_grace
        # 循环而不是一次 wait：认领循环可能在 _stop 置位的同一瞬间又抓了一个任务进来。
        while self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.wait([run for run, _ctx in self._running.values()], timeout=remaining)
        stragglers = [run for run, _ctx in self._running.values()]
        if stragglers:
            self._log.warning("tasks_cancelled_on_exit", count=len(stragglers))
            for run in stragglers:
                run.cancel()
            await asyncio.gather(*stragglers, return_exceptions=True)
        for job in self._bg:
            job.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        try:
            async with self._factory() as session:
                await instances.mark_stopped(session, self.instance_id)
                await session.commit()
        except Exception:  # noqa: BLE001 退出路径上写不进去也只能记一笔
            self._log.exception("instance_mark_stopped_failed")
        await self._chat_logs.drain(10)
        runtime_transport.configure(None)
        await self._listener.stop()
        if self._media_fetcher is not None:
            await self._media_fetcher.aclose()
        await self._engine.dispose()

    # ---- 槽位 -------------------------------------------------------------

    async def _setting(self, key: str, override: int | None) -> int:
        if override is not None:
            return override
        return int(await self._store.get(key, SETTING_DEFAULTS[key]))

    async def _max_concurrent(self) -> int:
        return await self._setting("max_concurrent_tasks", self._max_override)

    async def _fast_slots(self) -> int:
        return await self._setting("fast_lane_slots", self._fast_override)

    async def _slots(self, lane: str) -> int:
        """这条车道还能再接几个任务。fast 独占 fast_lane_slots，normal 拿剩下的。"""
        fast = await self._fast_slots()
        limit = fast if lane == "fast" else max(await self._max_concurrent() - fast, 0)
        used = sum(
            1
            for _run, ctx in self._running.values()
            if ctx.task.lane == lane and ctx.task.kind not in UNSLOTTED
        )
        return limit - used

    # ---- 认领 -------------------------------------------------------------

    async def _claim_loop(self, lane: str) -> None:
        wake = self._wake[lane]
        while not self._stop.is_set():
            # 先清再判：清完到判之间有任务跑完或入队，这一轮的检查就已经看得见；判完到 wait
            # 之间才发生，事件已经被重新置位，wait 立即返回。两头都不会丢唤醒。
            wake.clear()
            claimed: Task | None = None
            try:
                if not self.draining and await self._slots(lane) > 0:
                    async with self._factory() as session:
                        claimed = await tasks.claim(
                            session, lane=lane, instance_id=self.instance_id
                        )
                        await session.commit()
            except Exception:  # noqa: BLE001 库抖一下不能把认领循环打死
                self._log.exception("task_claim_failed", lane=lane)
                await asyncio.sleep(self._poll)
                continue
            if claimed is not None:
                self._spawn(claimed)
                continue
            await self._wait_for_work(wake)

    async def _wait_for_work(self, wake: asyncio.Event) -> None:
        """等「有新任务入队」或「有槽位腾出」，`poll_interval` 到点兜底返回。"""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), self._poll)

    async def _browser_receipts_loop(self) -> None:
        from coreman.core.auth.private_mcp_turn import files_enabled
        from coreman.core.feishu_personal import browser_receipts
        from coreman.core.systems_catalog import member

        while not self._stop.is_set():
            try:
                if not self.draining and files_enabled():
                    issuance = await member.issuance(
                        self._cipher,
                        self._store,
                        external_key=self._external_jwt_key,
                        providers=self._business_token_providers,
                    )
                    await browser_receipts.tick(self._factory, issuance)
            except Exception as exc:
                self._log.warning("browser_receipts_failed", error_type=type(exc).__name__)
            await asyncio.sleep(10)

    async def _queued_loop(self) -> None:
        """`tasks_queued` 的唯一消费者：收到就叫醒所有车道。

        监听器每个通道只有一个事件，`wait` 取走即清。两条认领循环若直接去等它，一条的认领语句
        还没返回（快照早于入队）时另一条先醒来，就把这次唤醒吃掉了：前者落空回去等待，只能干等
        兜底轮询。车道事件由认领循环自己先清再判，转一手就不会丢。
        """
        while not self._stop.is_set():
            if await self._listener.wait("tasks_queued", timeout=self._poll):
                for event in self._wake.values():
                    event.set()

    def _spawn(self, task: Task) -> None:
        ctx = TaskContext(
            task=task,
            instance_id=self.instance_id,
            session_factory=self._factory,
            settings_store=self._store,
            cipher=self._cipher,
            relay_client_factory=self._relay_factory,
            chat_logs=self._chat_logs,
            public_base_url=self._public_base_url,
            cloud_proxy_ready=self._cloud_proxy_ready,
            session_store_ready=self._session_store_ready,
            cloud_proxy_policy=self._cloud_proxy_policy,
            external_jwt_key=self._external_jwt_key,
            business_token_providers=self._business_token_providers,
            openuserid=self._openuserid,
            media_fetcher=self._media_fetcher,
            transcriber=self._transcriber,
            handoff_summarizer=self._handoff_summarizer,
            tmp_store=self._tmp_store,
        )
        run = asyncio.create_task(self._run(ctx), name=f"task-{task.id}")
        self._running[task.id] = (run, ctx)
        run.add_done_callback(functools.partial(self._on_task_done, task.id))

    def _on_task_done(self, task_id: int, run: asyncio.Task[None]) -> None:
        self._running.pop(task_id, None)
        if not run.cancelled() and (crash := run.exception()) is not None:
            self._log.error("task_runner_crashed", task_id=task_id, **failure_fields(crash))
        # 槽位腾出来了，两条车道都叫醒：normal 的上限是「总额 - fast」，fast 任务结束也放宽它。
        for event in self._wake.values():
            event.set()

    # ---- 执行 -------------------------------------------------------------

    async def _run(self, ctx: TaskContext) -> None:
        # 排障要能按任务号把这个任务的日志全捞出来：从第一行起就带，不等开流。
        ctx.bind_task()
        try:
            async with self._factory() as session:
                await tasks.start(session, ctx.task.id)
                # 个人助理的任务：这之后的异常日志只留类型与调用栈（每个任务各自一个上下文）。
                await sealed.guard_logs(session, ctx.task.bot_id)
                await session.commit()
            handler = self._handlers.get(ctx.task.kind)
            if handler is None:
                ctx.log.warning("task_unknown_kind", kind=ctx.task.kind)
                await self._fail(ctx, "unknown_kind", f"未知任务种类 {ctx.task.kind}")
                return
            await handler.run(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 处理器出什么事都只算这一个任务失败
            if outage.unavailable(exc):
                # 库连不上超过了等待上限：只记类型，原因写成库不可用，给用户的说明也按它写。
                ctx.log.warning("task_handler_db_unavailable", error=type(exc).__name__)
                code, message = outage.ERROR_CODE, f"数据库暂时不可用: {type(exc).__name__}"
            elif outage.deadlocked(exc):
                ctx.log.warning("task_handler_deadlocked", error=type(exc).__name__)
                code, message = outage.DEADLOCK_CODE, "和别的操作同时改同一条数据，没能写入"
            else:
                ctx.log.exception("task_handler_crashed", kind=ctx.task.kind)
                code, message = type(exc).__name__, f"{type(exc).__name__}: {exc}"
            await self._fail(ctx, code, message, crashed=True)
        finally:
            ctx.unbind_task()

    async def _fail(
        self, ctx: TaskContext, code: str, message: str, *, crashed: bool = False
    ) -> None:
        """把失败落回 tasks；流已经开了就补一个终态，别让用户那边一直转圈。

        开流之后崩的，对话记录停在进行中：同一事务里按出错结掉，保留开流时写下的内容。
        处理器在开流之前崩的（`crashed`）没有流可补，主动回一句（见 `_tell_crashed`）。

        库暂时连不上时等它恢复再记（最多 `outage.FAIL_RECORD_SECONDS`）：整个记录是一个事务，
        先读后写，重来一遍不会记两次；等的这段任务还在本进程里心跳，不会被看护收走。
        """

        async def record() -> None:
            async with self._factory() as session:
                row = await tasks.get(session, ctx.task.id)
                failed = row is not None and row.status in tasks.ACTIVE
                if row is not None and failed:
                    await tasks.finish(
                        session,
                        ctx.task.id,
                        status="failed",
                        error_code=code,
                        error_message=message,
                        bot_id=ctx.task.bot_id,
                    )
                    await chat_logs.close_running(
                        session,
                        ctx.task.id,
                        status="error",
                        error_code=code,
                        error_message=message,
                        bot_id=ctx.task.bot_id,
                    )
                    await recover.lost(
                        session,
                        row,
                        error_code=code if code in wakeups.RETRYABLE else wakeups.CRASHED,
                        reason="平台处理出错，这一轮中断了",
                        now=datetime.now(UTC),
                        base_url=ctx.public_base_url,
                    )
                stream = await streams.get(session, ctx.task.id)
                if stream is not None and not stream.is_complete:
                    done = row is not None and row.status == "succeeded"
                    await streams.complete(
                        session,
                        ctx.task.id,
                        final_text=self._crashed_text(ctx, stream, code, done=done),
                        bot_id=ctx.task.bot_id,
                    )
                elif stream is None and row is not None and failed and crashed:
                    await self._tell_crashed(session, ctx, row, code)
                await session.commit()

        try:
            await outage.settle(record, what="task_failure")
        except Exception:  # noqa: BLE001 记不下失败也不能再抛一层
            ctx.log.exception("task_failure_record_failed")

    def _crashed_text(
        self, ctx: TaskContext, stream: TaskStream, code: str, *, done: bool = False
    ) -> str:
        """开流之后崩了的终稿：说明是平台处理出错（带任务编号），不是运行时连接出错。

        终稿会整个换掉已经推出去的正文，所以写到一半的内容照留、说明接在后面。只发终稿的轮次
        （旁听、调度，`_observe`）没有给人看过半截内容，不带。

        `done`：任务已经记成功，只是等库恢复超过了上限、终稿没写上。不能说「没有做完，请再发一次」
        （照做会把做过的事重做一遍）：补上那份终稿，还没定稿就只给已写出的正文。
        """
        written = "" if stream.reply_context.get("_observe") else stream.pending_text.rstrip()
        if done and code == outage.ERROR_CODE and (text := ctx.redact(ctx.final_text) or written):
            return text
        notice = msg(_crash_notice(code), ctx.locale, task_id=ctx.task.id)
        return f"{written}\n\n{notice}" if written else notice

    async def _tell_crashed(
        self, session: AsyncSession, ctx: TaskContext, task: Task, code: str
    ) -> None:
        """处理器在开流之前就崩了：主动回一句，别让发消息的人一直等一条不会来的回复。

        只告诉确实在等的人（见 `tell_asker`）。
        """
        text = msg(_crash_notice(code), ctx.locale, task_id=task.id)
        await tell_asker(session, task, reason="crashed", text=text)

    # ---- 心跳 / 取消 / 配置 ------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        # 不看 self._stop：优雅退出期间在途任务还在跑，心跳断了会被巡检当成失联进程。
        # 这里是任务行 heartbeat_at 的唯一写入方：处理器不再各起一条心跳协程，同一任务每轮只写
        # 一次。所有在跑任务一轮合成一条语句：逐个写的话库一慢一轮就可能拖过失联判定的时限。
        # 取消的兜底传导与失联（LOST）判定都在 ctx.on_heartbeat 里，语义不变。
        while True:
            try:
                async with self._factory() as session:
                    drain = await instances.heartbeat(
                        session, self.instance_id, running=len(self._running)
                    )
                    await session.commit()
                if drain and not self.draining:
                    self.draining = True
                    self._hand_over()
                    self._log.info("drain_requested")
            except Exception:  # noqa: BLE001 心跳失败下一轮再来
                self._log.exception("heartbeat_failed")
            contexts = [ctx for _run, ctx in self._running.values()]
            if contexts:
                try:
                    async with self._factory() as session:
                        states = await tasks.heartbeat_many(
                            session, [ctx.task.id for ctx in contexts]
                        )
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 这一轮整批没写上，下一轮再来
                    self._log.warning(
                        "task_heartbeat_failed", error=type(exc).__name__, tasks=len(contexts)
                    )
                else:
                    for ctx in contexts:
                        # 不在结果里的：行此刻被别的事务锁着，这一轮没写它，下一轮再来。
                        if ctx.task.id in states:
                            ctx.on_heartbeat(*states[ctx.task.id])
            if self.draining and not self._running:
                self.request_stop("drained")
                return
            await asyncio.sleep(self.heartbeat_seconds)

    async def _cancel_loop(self) -> None:
        while not self._stop.is_set():
            payloads = await self._listener.wait("task_cancel", timeout=self._poll)
            for payload in payloads:
                try:
                    await self._apply_cancel(int(payload.get("task_id", -1)))
                except Exception:  # noqa: BLE001 取消传导失败还有心跳兜底
                    self._log.exception("task_cancel_failed", payload=payload)

    async def _apply_cancel(self, task_id: int) -> None:
        entry = self._running.get(task_id)
        if entry is None:
            return
        ctx = entry[1]
        async with self._factory() as session:
            # 通知里只有 task_id，原因要回表拿；顺带确认这一行确实还处于「被请求取消」的状态，
            # 别把一个刚好写完 finish、只是协程还没退出的任务误标成取消。
            state, reason = await tasks.heartbeat(session, task_id)
            await session.commit()
        if state is tasks.Heartbeat.CANCELLED:
            ctx.request_cancel(reason or "cancelled")

    async def _config_loop(self) -> None:
        while not self._stop.is_set():
            if await self._listener.wait("config_changed", timeout=self._poll):
                self._store.invalidate()
