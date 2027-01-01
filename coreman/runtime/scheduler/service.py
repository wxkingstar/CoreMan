"""scheduler 进程：单主看护。

集群里可以起多个 scheduler，同一时刻只有一个在干活——选主靠 PostgreSQL 的会话级咨询锁，锁挂
在一条独立的 asyncpg 连接上：进程一死连接就断、锁自动释放，备用实例几秒内接手，不需要额外的
心跳表、租约表或任何「上一任真的死了吗」的判断。非主实例除了每 `leader_retry_seconds` 试一次
锁之外，不碰任何业务表。

主实例三个节奏：

| 节奏 | 动作 |
| --- | --- |
| `tick_seconds` | 掉线任务收尸、放掉死网关的租约、标记死实例、回收网关丢下的出站尝试 |
| `cleanup_seconds` | 删过期的流 / 过期会话，清早已停掉的实例行 |
| `retention_seconds` | 按保留期分批删终态任务、入站事件与出站条目 |

cron 调度每 10 秒独立运行，通知消费者单独投递；企微扫码会话每 3 秒兜底轮询一次；通讯录每
`CONTACT_SYNC_INTERVAL_HOURS` 全量同步一次（每 5 分钟看一眼是否到期）；配了 `RULES_BACKUP_REPO`
与令牌时，员工规则文档每天备份一次（每 10 分钟看一眼是否到期）；开了调度员知识库时每天抽取并
编译一次（同样每 10 分钟看一眼）。任务平台分四条：GitHub 事件、到点接着做的各 5 秒一轮，读群
消息、其余几步（账本、截止、巡检、PR 轮询等）各 30 秒一轮，一条慢了不拖别的。
个人助理的开通与停用、盯消息、投递（交回事项与顺带检查）各有一条独立的循环，每 5 秒一次：
里面有对节点与飞书的网络调用，慢了、出错了只影响它们自己。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import asyncpg
from sqlalchemy.ext.asyncio import AsyncSession

from coreman import __version__
from coreman.core.bus import instances
from coreman.core.bus.notify import asyncpg_dsn
from coreman.core.config import get_settings
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.logging import failure_fields
from coreman.core.runtime_nodes import transport as runtime_transport
from coreman.core.settings_store import SettingsStore
from coreman.runtime.base import HEALTH_PORTS, Service
from coreman.runtime.scheduler import contacts, cron, notifications, reaper

# hashtext 把锁名压成 int4，pg_try_advisory_lock 隐式提升成 bigint；同名即同锁，跨实例通用。
LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('coreman-scheduler'))"
LOCK_NAME = "coreman-scheduler"
# 咨询锁连接断了、暂时连不上时会遇到的错，丢掉连接下一轮重连：网络层的 OSError、服务端报的
# PostgresError，以及连接在一条语句的两次往返之间断开时 asyncpg 自己报的 InterfaceError
# （connection is closed）。其余的是程序错误，不在这里重试：选主循环退出，由 `/health` 报出来。
LOCK_CONNECTION_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
MAX_HEARTBEAT_SECONDS = 10.0
RECONCILE_SECONDS = 300.0
CONTACT_SYNC_CHECK_SECONDS = 300.0
RULES_BACKUP_CHECK_SECONDS = 600.0
WORKSPACE_COPIES_CHECK_SECONDS = 600.0
KNOWLEDGE_CHECK_SECONDS = 600.0
# 「给我的建议」：多久认领一次本人排的复盘，同时最多生成几份。
USAGE_ADVICE_SECONDS = 5.0
USAGE_ADVICE_PARALLEL = 2
# 任务平台不赶时间的几步（账本镜像、截止提醒、巡检、PR 轮询等）和读群消息。
WORK_TASKS_SECONDS = 30
# GitHub 事件、到点该接着做的：发生后最多这么久就处理。
WORK_TASK_WAKE_SECONDS = 5.0
# 任务平台的一步跑得比这久就记一条日志。
WORK_TASK_SLOW_SECONDS = 5.0
# 合并卡、发布卡点了同意后平台去合并、发布：点完到动手最多这么久，同时最多推进几件
# （要本人在发布服务那边再确认的，每次调用会等他几十秒，别人的不能排在后面）。
WORK_TASK_SHIP_SECONDS = 5.0
WORK_TASK_SHIP_PARALLEL = 4
# 运行节点断了，给有任务在等它的员工换一台：多久看一次。
WORK_TASK_FAILOVER_SECONDS = 60.0
# 个人助理的开通与停用：多久推进一次（授权完成后最多这么久就开通好）。
ASSISTANT_LIFECYCLE_SECONDS = 5.0
# 个人助理盯消息：多久认领一次到期的助理（每位助理自己的轮询间隔是 60 秒起）。
ASSISTANT_WATCH_SECONDS = 5.0
# 个人助理投递：多久对一次账、排一次交回（立即交回的条目从入箱到入队最多这么久）。
ASSISTANT_DELIVERY_SECONDS = 5.0
# 个人助理的冷启动与下班编译：5 秒看一次，所有者点完一道题到下一张卡片发出最多这么久。
ASSISTANT_SHIFT_SECONDS = 5.0


class SchedulerService(Service):
    """看护进程。

    Attributes:
        ready: `on_start` 跑完了（健康检查与用例看它）
        is_leader: 当前持有咨询锁，正在跑看护循环
    """

    def __init__(
        self,
        *,
        port: int = HEALTH_PORTS["scheduler"],
        tick_seconds: float = 15.0,
        cleanup_seconds: float = 60.0,
        retention_seconds: float = 3600.0,
        leader_retry_seconds: float = 5.0,
    ) -> None:
        super().__init__(
            "scheduler",
            port=port,
            heartbeat_seconds=min(MAX_HEARTBEAT_SECONDS, tick_seconds),
            log_heartbeat_seconds=30.0,
        )
        self.ready = False
        self.is_leader = False
        self._tick_seconds = tick_seconds
        self._cleanup_seconds = cleanup_seconds
        self._retention_seconds = retention_seconds
        self._leader_retry = leader_retry_seconds
        # 依赖都是纯构造（不连库、不要事件循环），放 __init__ 里 on_shutdown 才不必处处判空。
        settings = get_settings()
        self._engine = make_engine(settings.database_url)
        self._factory = make_session_factory(self._engine)
        self._store = SettingsStore(self._factory)
        self._dsn = asyncpg_dsn(settings.database_url)
        self._cipher = settings.build_cipher()
        self._lock_conn: asyncpg.Connection | None = None
        self._bg: list[asyncio.Task[None]] = []

    # ---- 生命周期 ---------------------------------------------------------

    async def on_start(self) -> None:
        try:
            await self._start()
        except Exception:
            # on_start 抛出时基类不会走 on_shutdown，连接池得自己收干净再往上抛。
            runtime_transport.configure(None)
            await self._engine.dispose()
            raise

    async def _start(self) -> None:
        # 健康探测经运行时反向通道发请求：复用本进程连接池，不需要 LISTEN 唤醒。
        runtime_transport.configure(self._factory)
        async with self._factory() as session:
            # capacity 对看护进程没有意义：它不认领任务，只有一个「在不在」。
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
                ("scheduler-leader", self._leader_loop()),
                ("scheduler-heartbeat", self._heartbeat_loop()),
                ("scheduler-notifications", self._notifications_loop()),
                ("scheduler-cron", self._cron_loop()),
                ("scheduler-escalations", self._escalations_loop()),
                ("scheduler-objects", self._objects_loop()),
                ("scheduler-workspace-copies", self._workspace_copies_loop()),
                ("scheduler-alerts", self._alerts_loop()),
                ("scheduler-relay-health", self._relay_health_loop()),
                ("scheduler-wecom-provisions", self._wecom_provisions_loop()),
                ("scheduler-feishu-app-scopes", self._feishu_app_scopes_loop()),
                ("scheduler-wecom-personal", self._wecom_personal_loop()),
                ("scheduler-tower-reconcile", self._tower_reconcile_loop()),
                ("scheduler-contact-sync", self._contact_sync_loop()),
                ("scheduler-rules-backup", self._rules_backup_loop()),
                ("scheduler-knowledge", self._knowledge_loop()),
                *(
                    (f"scheduler-usage-advice-{n}", self._usage_advice_loop())
                    for n in range(USAGE_ADVICE_PARALLEL)
                ),
                ("scheduler-assistant-lifecycle", self._assistant_lifecycle_loop()),
                ("scheduler-assistant-watch", self._assistant_watch_loop()),
                ("scheduler-assistant-delivery", self._assistant_delivery_loop()),
                ("scheduler-assistant-shift", self._assistant_shift_loop()),
                ("scheduler-work-tasks", self._work_tasks_loop()),
                ("scheduler-work-task-sources", self._work_task_sources_loop()),
                ("scheduler-work-task-github", self._work_task_github_loop()),
                ("scheduler-work-task-wakeups", self._work_task_wakeups_loop()),
                *(
                    (f"scheduler-work-task-ship-{n}", self._work_task_ship_loop())
                    for n in range(WORK_TASK_SHIP_PARALLEL)
                ),
                ("scheduler-work-task-failover", self._work_task_failover_loop()),
            )
        ]
        self.ready = True

    async def on_shutdown(self) -> None:
        self.ready = False
        for job in self._bg:
            job.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        self.is_leader = False
        # 关连接即释放咨询锁：备用实例下一次重试就能接手，不用等任何超时。
        await self._close_lock()
        try:
            async with self._factory() as session:
                await instances.mark_stopped(session, self.instance_id)
                await session.commit()
        except Exception:  # noqa: BLE001 退出路径上写不进去也只能记一笔
            self._log.exception("instance_mark_stopped_failed")
        runtime_transport.configure(None)
        await self._engine.dispose()

    async def _sleep(self, seconds: float) -> None:
        """睡到点或睡到收停止信号——退出不必等满一个周期。"""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    # ---- 选主 -------------------------------------------------------------

    async def _leader_loop(self) -> None:
        while not self._stop.is_set():
            if not await self._try_lock():
                await self._sleep(self._leader_retry)
                continue
            self.is_leader = True
            self._log.info("scheduler_leader_acquired", lock=LOCK_NAME)
            try:
                await self._tick_loop()
            finally:
                self.is_leader = False
                await self._close_lock()
                self._log.info("scheduler_leader_released")

    async def _try_lock(self) -> bool:
        """在专用连接上试一次咨询锁。连接留着复用，失败才丢掉重连。"""
        try:
            if self._lock_conn is None or self._lock_conn.is_closed():
                self._lock_conn = await asyncpg.connect(self._dsn)
            return bool(await self._lock_conn.fetchval(LOCK_SQL))
        except LOCK_CONNECTION_ERRORS as exc:
            self._log.warning("scheduler_lock_failed", error=type(exc).__name__)
            await self._close_lock()
            return False

    async def _lock_alive(self) -> bool:
        """锁连接还活着吗——断了就等于丢了主，得让出去重新竞争。

        不能只看 `is_closed()`：连接被对端掐掉时，本地往往要到下一次真正发查询才发现。
        """
        conn = self._lock_conn
        if conn is None or conn.is_closed():
            return False
        try:
            await conn.fetchval("SELECT 1")
        except LOCK_CONNECTION_ERRORS as exc:
            self._log.warning("scheduler_lock_lost", error=type(exc).__name__)
            return False
        return True

    async def _close_lock(self) -> None:
        conn, self._lock_conn = self._lock_conn, None
        if conn is None or conn.is_closed():
            return
        try:
            await conn.close(timeout=5)
        except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
            self._log.warning("scheduler_lock_close_failed", error=type(exc).__name__)

    # ---- 看护 -------------------------------------------------------------

    async def _tick_loop(self) -> None:
        """持锁期间的主循环。第一轮就顺带跑一次清理：刚接手的实例先把摊子收干净。

        判 worker 失联要等拿到看护权满一个判定周期：库重启（或连不上）时锁连接断开、看护权丢了，
        那段时间谁的心跳都写不进库；库恢复后重新拿到看护权，先给各 worker 补心跳的时间。
        """
        next_cleanup = next_retention = 0.0
        loop = asyncio.get_running_loop()
        reap_after = loop.time() + reaper.TASK_TIMEOUT_SECONDS
        while not self._stop.is_set() and await self._lock_alive():
            now = datetime.now(UTC)
            try:
                counts = await reaper.run_tick(
                    self._factory,
                    now,
                    chat_logs_factory=self._factory,
                    reap_lost=loop.time() >= reap_after,
                    base_url=get_settings().public_base_url,
                )
                from coreman.core.chat.bot_collaboration import tick as collaboration_tick

                try:
                    async with self._factory() as session:
                        counts["bot_collaborations"] = await collaboration_tick(session, now)
                        await session.commit()
                except Exception:  # noqa: BLE001 员工互助对账出错只算它自己的，不能挡住后面的项
                    counts["bot_collaborations"] = 0
                    self._log.exception("bot_collaboration_tick_failed")
                from coreman.core.chat.human_collaboration import tick as human_tick

                try:
                    async with self._factory() as session:
                        counts["human_collaborations"] = await human_tick(
                            session, now, self._cipher
                        )
                        await session.commit()
                except Exception:  # noqa: BLE001 向同事求助的看护出错只算它自己的，不能挡住后面的项
                    counts["human_collaborations"] = 0
                    self._log.exception("human_collaboration_tick_failed")
                from coreman.core.feishu_docs.resume import tick as docs_tick

                try:
                    async with self._factory() as session:
                        counts["feishu_doc_resumes"] = await docs_tick(session, now, self._cipher)
                        await session.commit()
                except Exception:  # noqa: BLE001 文档授权续接出错只算它自己的，不能挡住后面的项
                    counts["feishu_doc_resumes"] = 0
                    self._log.exception("feishu_docs_resume_tick_failed")
                from coreman.core.work_tasks.feishu_access import tick as work_feishu_tick

                try:
                    async with self._factory() as session:
                        counts["work_feishu_grants"] = await work_feishu_tick(
                            session, self._cipher, now
                        )
                        await session.commit()
                except Exception:  # noqa: BLE001 任务的飞书授权出错只算它自己的，不能挡住后面的项
                    counts["work_feishu_grants"] = 0
                    self._log.exception("work_feishu_access_tick_failed")
                from coreman.core.cloud_proxy.resume import tick as approval_tick

                try:
                    async with self._factory() as session:
                        counts["approval_resumes"] = await approval_tick(session, now)
                        await session.commit()
                except Exception:  # noqa: BLE001 审批续跑出错只算它自己的，不能挡住后面的项
                    counts["approval_resumes"] = 0
                    self._log.exception("cloud_proxy_resume_tick_failed")
                from coreman.core.assistants.approvals.service import tick as assistant_tick

                try:
                    async with self._factory() as session:
                        counts.update(await assistant_tick(session, now))
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 审批闸门一直出错，也不能挡住后面的清理
                    self._log.warning("assistant_approval_tick_failed", **failure_fields(exc))
                from coreman.core.systems_catalog import member_tower

                try:
                    async with self._factory() as session:
                        counts["member_writes_moved_to_feishu"] = await member_tower.fall_back(
                            session, now, self._cipher, await member_tower.wait_of(session)
                        )
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 Tower 一直出错，也不能挡住后面的清理
                    self._log.warning("member_write_fallback_failed", **failure_fields(exc))
                try:
                    async with self._factory() as session:
                        counts["member_writes_recovered"] = await member_tower.recover_stuck(
                            session, now
                        )
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 收口出错，也不能挡住后面的清理
                    self._log.warning("member_write_recover_failed", **failure_fields(exc))
                from coreman.core.chat import background_runs

                try:
                    async with self._factory() as session:
                        counts.update(await background_runs.tick(session, now))
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 后台阶段看护出错不能挡住后面的清理
                    self._log.warning("background_runs_tick_failed", **failure_fields(exc))
                from coreman.core.assistants import transcripts as assistant_transcripts

                try:
                    async with self._factory() as session:
                        ttl = int(await self._store.get("session_ttl_hours", default=72))
                        counts["assistant_transcripts_purged"] = await assistant_transcripts.purge(
                            session, now - timedelta(hours=ttl + 24)
                        )
                        await session.commit()
                except Exception as exc:  # noqa: BLE001 转录清理出错不能挡住后面的清理
                    self._log.warning("assistant_transcript_purge_failed", **failure_fields(exc))
                if time.monotonic() >= next_cleanup:
                    counts.update(await reaper.run_cleanup(self._factory, self._store, now))
                    from coreman.core.knowledge import global_skills

                    try:
                        async with self._factory() as session:
                            counts["global_skill_installs"] = await global_skills.sweep(
                                session, self._cipher
                            )
                            await session.commit()
                    except Exception as exc:  # noqa: BLE001 补装出错不能挡住后面的清理
                        self._log.warning("global_skill_sweep_failed", **failure_fields(exc))
                    next_cleanup = time.monotonic() + self._cleanup_seconds
                if time.monotonic() >= next_retention:
                    counts.update(await reaper.run_retention(self._factory, now))
                    next_retention = time.monotonic() + self._retention_seconds
            except Exception:  # noqa: BLE001 一轮看护出错不能让进程丢主、更不能让它退出
                self._log.exception("scheduler_tick_failed")
            else:
                # 只在真的动过东西时记一行：空转日志每 15 秒一条，几天就把检索淹了。
                hits = {key: value for key, value in counts.items() if value}
                if hits:
                    self._log.info("scheduler_reaped", **hits)
            await self._sleep(self._tick_seconds)

    async def _heartbeat_loop(self) -> None:
        """实例心跳。看护进程没有在跑的任务，running 恒为 0。"""
        while not self._stop.is_set():
            try:
                async with self._factory() as session:
                    await instances.heartbeat(session, self.instance_id, 0)
                    await session.commit()
            except Exception:  # noqa: BLE001 库抖一下不能把心跳循环打死
                self._log.exception("instance_heartbeat_failed")
            await self._sleep(self.heartbeat_seconds)

    async def _notifications_loop(self) -> None:
        while not self._stop.is_set():
            try:
                # 选主循环独占咨询锁连接；这里不能并发在同一 asyncpg 连接执行查询。
                # 瞬时丢主的重叠窗口由 outbox 行锁防止重复领取。
                if self.is_leader:
                    if await notifications.deliver_one(self._factory, self._cipher):
                        continue
            except Exception:
                self._log.exception("notification_delivery_failed")
            await self._sleep(1)

    async def _cron_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    now = datetime.now(UTC)
                    await cron.recover_runs(self._factory, now, self._cipher)
                    await cron.run_tick(self._factory, now)
            except Exception:
                self._log.exception("cron_tick_failed")
            await self._sleep(10)

    async def _escalations_loop(self) -> None:
        from coreman.core.escalations.media_recovery import recover
        from coreman.core.escalations.service import tick

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    async with self._factory() as session:
                        await tick(session, datetime.now(UTC))
                        await recover(session, datetime.now(UTC))
                        await session.commit()
            except Exception:
                self._log.exception("escalation_tick_failed")
            await self._sleep(30)

    async def _work_task_step(
        self, name: str, run: Callable[[AsyncSession, datetime], Awaitable[int]]
    ) -> None:
        """跑任务平台的一步：自己的会话和事务，出错只记日志；慢的记一条耗时。"""
        began = time.monotonic()
        try:
            async with self._factory() as session:
                count = await run(session, datetime.now(UTC))
                await session.commit()
            if count:
                self._log.info("work_tasks_tick", step=name, count=count)
        except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
            self._log.warning("work_task_step_failed", step=name, **failure_fields(exc))
        seconds = time.monotonic() - began
        if seconds > WORK_TASK_SLOW_SECONDS:
            self._log.info("work_task_step_slow", step=name, seconds=round(seconds, 1))

    async def _work_tasks_loop(self) -> None:
        """任务平台不赶时间的几步：账本镜像、截止提醒、巡检、等你处理、PR 轮询、附件清理、
        看有没有没人管的事。

        一步一步来，各有各的会话：一步出错不跳过后面的。GitHub 事件、到点接着做、读群消息另有
        循环（见下面三条），不排在这些后面。
        """
        from coreman.core.chat import decider as decider_mod
        from coreman.core.work_tasks import (
            aftercare,
            attachments,
            due,
            github_hooks,
            github_token,
            ledger,
            nobody,
            nudges,
            patrol,
            pr_watch,
            reach,
            review_pass,
            stalled,
            takeover,
            unanswered,
            waiting_digest,
            watch,
        )

        base_url = get_settings().public_base_url
        unattended = nobody.Watch()
        judged: dict[int, datetime] = {}  # 各件上次问判断模型的时间，重启从头数

        async def patrolled(session: AsyncSession, now: datetime) -> int:
            # 调度员牵头的事停了就叫醒它；复盘前先问判断模型。
            decider = decider_mod.from_settings(get_settings())
            return await patrol.tick(session, now, decider, judged)

        async def watched(session: AsyncSession, now: datetime) -> int:
            # 收 GitHub webhook 时合并当场就记，轮询只作兜底、隔得更久。
            every = pr_watch.FALLBACK_EVERY if github_hooks.enabled() else pr_watch.CHECK_EVERY
            return await pr_watch.tick(session, now, github_token.configured(), every=every)

        async def swept(session: AsyncSession, now: datetime) -> int:
            await attachments.sweep(session, now)
            return 0

        steps: tuple[tuple[str, Callable[[AsyncSession, datetime], Awaitable[int]]], ...] = (
            ("ledger", lambda session, now: ledger.sync(session, now)),
            ("due", lambda session, now: due.tick(session, now, base_url)),
            ("due_asks", lambda session, now: due.remind_asks(session, now, self._cipher)),
            # 验收快到期的提醒、到期自动通过（要读 GitHub）。
            ("auto_pass", lambda session, now: review_pass.tick(session, now, base_url)),
            # 交付时安排的：约好的时间到了开工，清单太久没选的归档。
            ("aftercare", lambda session, now: aftercare.tick(session, now, base_url)),
            # 派给人的一个工作日没响应告诉提出人；说「不用做」没人回应的自动关闭。
            ("unanswered", lambda session, now: unanswered.tick(session, now, base_url)),
            # 任务卡对方收不到（发卡的员工对他不可见）：换调度员补发，再不行就说出来。
            ("reach", lambda session, now: reach.tick(session, now, base_url)),
            ("patrol", patrolled),
            # 线上验收约好再看的时间到了。
            ("watch", lambda session, now: watch.tick(session, now)),
            # 等你处理的消息流卡片、每天 10 点发给被等的人的汇总卡：都不用模型。
            ("nudges", lambda session, now: nudges.pending_tick(session, now)),
            ("digest", lambda session, now: waiting_digest.tick(session, now, base_url)),
            # 卡在别人手里满一个工作日：11 点私聊告诉提需求的人。
            ("stalled", lambda session, now: stalled.tick(session, now, base_url)),
            # 在本地开发、部署了却没说改好的：问他一次。
            ("local_dev", lambda session, now: takeover.tick(session, now, base_url)),
            ("pr_watch", watched),
            ("attachments", swept),
            # 没人管的事：只记下来、写告警日志，不补叫。
            ("nobody", lambda session, now: nobody.tick(session, now, unattended)),
        )
        while not self._stop.is_set():
            if self.is_leader:
                for name, step in steps:
                    await self._work_task_step(name, step)
            await self._sleep(WORK_TASKS_SECONDS)

    async def _work_task_sources_loop(self) -> None:
        """依据的群消息被撤回、改过：暂停复盘或交回员工。要逐条读飞书，读得慢只慢它自己。"""
        from coreman.core.work_tasks import sources

        base_url = get_settings().public_base_url
        while not self._stop.is_set():
            if self.is_leader:
                await self._work_task_step(
                    "sources",
                    lambda session, now: sources.tick(session, now, self._cipher, base_url),
                )
            await self._sleep(WORK_TASKS_SECONDS)

    async def _work_task_github_loop(self) -> None:
        """GitHub 事件：CI 结果交回等它的任务，合并、冲突、发布结果叫醒牵头的员工。

        没收 webhook 时也跑：轮询（pr_watch）看到的合并、关掉由它叫醒。
        """
        from coreman.core.systems_catalog.service import Issuance
        from coreman.core.work_tasks import github_hooks

        async def step(session: AsyncSession, now: datetime) -> int:
            settings = get_settings()
            # 自动发合并卡时，向发布服务查会一起上线的改动要用（见 merge_ready）。
            issuance = Issuance(
                cipher=self._cipher,
                issuer=str(await self._store.get("jwt_issuer", default="coreman")),
                external_key=settings.external_jwt_key,
                providers=settings.business_token_providers,
            )
            return await github_hooks.tick(
                session,
                now,
                github_hooks.config(),
                issuance=issuance,
                base_url=settings.public_base_url,
            )

        while not self._stop.is_set():
            if self.is_leader:
                await self._work_task_step("github_hooks", step)
            await self._sleep(WORK_TASK_WAKE_SECONDS)

    async def _work_task_wakeups_loop(self) -> None:
        """外部条件解开了（额度恢复、中断后重试、审批有结果、运行节点恢复或升级）：接着做。
        发出去的卡片、表单过期了没人处理的，也在这里交回员工。

        别处（审批回调、换了账号）只把时间提前，靠这里接着做，所以隔得短。
        """
        from coreman.core.work_tasks import expiry, wakeups

        base_url = get_settings().public_base_url
        while not self._stop.is_set():
            if self.is_leader:
                await self._work_task_step(
                    "wakeups", lambda session, now: wakeups.tick(session, now, base_url)
                )
                await self._work_task_step(
                    "expiry", lambda session, now: expiry.tick(session, now, base_url)
                )
            await self._sleep(WORK_TASK_WAKE_SECONDS)

    async def _work_task_ship_loop(self) -> None:
        """合并卡、发布卡点了同意：平台以点的人的身份合并、发布（单独成循环，调外部慢了不拖别的）。"""
        from coreman.core.systems_catalog.service import Issuance
        from coreman.core.work_tasks import ship

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    settings = get_settings()
                    issuance = Issuance(
                        cipher=self._cipher,
                        issuer=str(await self._store.get("jwt_issuer", default="coreman")),
                        external_key=settings.external_jwt_key,
                        providers=settings.business_token_providers,
                    )
                    await ship.tick(
                        self._factory,
                        datetime.now(UTC),
                        issuance,
                        base_url=settings.public_base_url,
                    )
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("work_task_ship_failed", **failure_fields(exc))
            await self._sleep(WORK_TASK_SHIP_SECONDS)

    async def _work_task_failover_loop(self) -> None:
        """运行节点断了：给有任务在等它的员工换一台接着做。"""
        from coreman.core.work_tasks import failover

        watch = failover.Watch()
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    moved = await failover.tick(
                        self._factory, self._store, self._cipher, watch, datetime.now(UTC)
                    )
                    if moved:
                        self._log.info("work_task_failover", moved=moved)
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("work_task_failover_tick_failed", **failure_fields(exc))
            await self._sleep(WORK_TASK_FAILOVER_SECONDS)

    async def _relay_health_loop(self) -> None:
        from coreman.core.observability.relay_health import tick

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    async with asyncio.timeout(60):
                        await tick(self._factory, datetime.now(UTC))
            except Exception:
                self._log.error("relay_health_evaluation_failed")
            await self._sleep(60)

    async def _alerts_loop(self) -> None:
        from coreman.core.observability.alerts import tick

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    async with asyncio.timeout(10), self._factory() as session:
                        await tick(session, datetime.now(UTC))
                        await session.commit()
            except Exception:
                self._log.error("alerts_evaluation_failed")
            await self._sleep(30)

    async def _tower_reconcile_loop(self) -> None:
        """回调丢了的审批决定靠它兜底；Tower 没配置时不起作用。"""
        from coreman.core.cloud_proxy import reconcile

        settings = get_settings()
        key = settings.tower_sender_key.get_secret_value() if settings.tower_sender_key else ""
        while not self._stop.is_set():
            try:
                if self.is_leader and settings.tower_url and key:
                    stats = await reconcile.run(
                        self._factory, self._store, tower_url=settings.tower_url, sender_key=key
                    )
                    if stats["matched"]:
                        self._log.info("tower_reconciled", **stats)
            except Exception as exc:  # noqa: BLE001 Tower 不可达是常态，下一轮再试；不记异常体以免带出地址
                self._log.warning("tower_reconcile_failed", **failure_fields(exc))
            await self._sleep(RECONCILE_SECONDS)

    async def _contact_sync_loop(self) -> None:
        """通讯录定时全量同步：上次全量同步之后入职的员工不必等管理员手动点同步才进库。"""
        hours = get_settings().contact_sync_interval_hours
        if not hours:
            # 没开：原地等到停止。后台协程提前返回会被基类当成意外退出。
            await self._stop.wait()
            return
        interval = timedelta(hours=hours)
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    counts = await contacts.run_due(
                        self._factory, self._cipher, datetime.now(UTC), interval
                    )
                    hits = {key: value for key, value in counts.items() if value}
                    if hits:
                        self._log.info("contact_sync_tick", **hits)
            except Exception:
                self._log.exception("contact_sync_tick_failed")
            await self._sleep(CONTACT_SYNC_CHECK_SECONDS)

    async def _rules_backup_loop(self) -> None:
        """员工规则文档每日备份到共用 GitHub 仓库；没配仓库或令牌时不起作用。"""
        from coreman.core.bots import rules_backup

        settings = get_settings()
        repo = settings.rules_backup_repo or ""
        token = (
            settings.rules_backup_token.get_secret_value() if settings.rules_backup_token else ""
        )
        if not repo or not token:
            # 没配：同通讯录同步，原地等到停止。
            await self._stop.wait()
            return
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    report = await rules_backup.run_due(
                        self._factory, self._store, repo, token, datetime.now(UTC)
                    )
                    if report is not None:
                        statuses = [b["status"] for b in report.get("bots", {}).values()]
                        self._log.info(
                            "rules_backup_done",
                            commit=report.get("commit"),
                            changed_files=report.get("changed_files"),
                            error=report.get("error"),
                            **{s: statuses.count(s) for s in set(statuses)},
                        )
            except Exception:
                self._log.exception("rules_backup_failed")
            await self._sleep(RULES_BACKUP_CHECK_SECONDS)

    async def _knowledge_loop(self) -> None:
        """调度员知识库每天抽取并编译一次；没开或没指定承接员工时不起作用。"""
        from coreman.core.kb import runner

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    report = await runner.run_due(
                        self._factory, self._store, datetime.now(UTC), cipher=self._cipher
                    )
                    if report is not None:
                        self._log.info(
                            "knowledge_run_done",
                            **{
                                key: report.get(key)
                                for key in (
                                    "status",
                                    "mode",
                                    "provider",
                                    "batches",
                                    "extracted",
                                    "dropped",
                                    "compiled",
                                    "more",
                                    "error",
                                )
                            },
                        )
            except Exception:
                self._log.exception("knowledge_run_failed")
            await self._sleep(KNOWLEDGE_CHECK_SECONDS)

    async def _usage_advice_loop(self) -> None:
        """「给我的建议」：本人在管理台点了才有活，一份跑几分钟，所以单独成循环。"""
        from coreman.core import usage_advice

        base_url = get_settings().public_base_url
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    status = await usage_advice.run_one(self._factory, base_url, datetime.now(UTC))
                    if status is not None:
                        self._log.info("usage_advice_finished", status=status)
            except Exception:
                self._log.exception("usage_advice_loop_failed")
            await self._sleep(USAGE_ADVICE_SECONDS)

    async def _assistant_lifecycle_loop(self) -> None:
        """个人助理的开通与停用：单独一条循环，里面对节点与飞书的调用慢了、出错了都只影响它自己。"""
        from coreman.core.assistants import lifecycle_runner

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    counts = await lifecycle_runner.tick(
                        self._factory, self._cipher, datetime.now(UTC)
                    )
                    hits = {key: value for key, value in counts.items() if value}
                    if hits:
                        self._log.info("assistant_lifecycle", **hits)
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("assistant_lifecycle_failed", **failure_fields(exc))
            await self._sleep(ASSISTANT_LIFECYCLE_SECONDS)

    async def _assistant_watch_loop(self) -> None:
        """个人助理盯消息：单独一条循环，以所有者身份调飞书慢了、出错了都只影响它自己。"""
        from coreman.core.assistants import watch

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    counts = await watch.tick(self._factory, self._cipher, datetime.now(UTC))
                    hits = {key: value for key, value in counts.items() if value}
                    if hits:
                        self._log.info("assistant_watch", **hits)
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("assistant_watch_failed", **failure_fields(exc))
            await self._sleep(ASSISTANT_WATCH_SECONDS)

    async def _assistant_delivery_loop(self) -> None:
        """个人助理的投递：把到点的条目排成交回轮次，给子任务对账，再做盯消息顺带的检查，
        最后把到了时点的摘要与紧急汇报发给所有者。

        单独一条循环。
        """
        from coreman.core.assistants import delivery, delivery_checks, digest, jobs

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    now = datetime.now(UTC)
                    counts = await delivery.tick(self._factory, now)
                    # 子任务：超时、没走到收尾的轮次、要重投的结论。
                    counts.update(await jobs.tick(self._factory, now))
                    counts.update(await delivery_checks.tick(self._factory, self._cipher, now))
                    counts.update(await digest.tick(self._factory, now))
                    hits = {key: value for key, value in counts.items() if value}
                    if hits:
                        self._log.info("assistant_delivery", **hits)
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("assistant_delivery_failed", **failure_fields(exc))
            await self._sleep(ASSISTANT_DELIVERY_SECONDS)

    async def _assistant_shift_loop(self) -> None:
        """个人助理的冷启动与下班编译：单独一条循环，里面对飞书的调用慢了、出错了只影响它自己。

        先冷启动后编译：冷启动刚做完的助理，同一轮里就能被编译那一半看到。
        """
        from coreman.core.assistants import cold_start, compiling

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    now = datetime.now(UTC)
                    hits = {
                        key: value
                        for key, value in (
                            await cold_start.tick(self._factory, self._cipher, now)
                        ).items()
                        if value
                    }
                    compiled = await compiling.tick(self._factory, now)
                    hits.update(
                        {f"compile_{key}": value for key, value in compiled.items() if value}
                    )
                    if hits:
                        self._log.info("assistant_shift", **hits)
            except Exception as exc:  # noqa: BLE001 出错只记类型，下一轮再来
                self._log.warning("assistant_shift_failed", **failure_fields(exc))
            await self._sleep(ASSISTANT_SHIFT_SECONDS)

    async def _wecom_provisions_loop(self) -> None:
        """替已经离开页面的发起人取回扫码结果：二维码等于密钥，拿到结果越早，泄露窗口越小。"""
        from coreman.core.wecom_bots import service as provisions

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    counts = await provisions.sweep(self._factory, self._cipher)
                    if counts["wecom_secrets_expired"]:
                        self._log.info("wecom_provisions_swept", **counts)
            except Exception:
                self._log.exception("wecom_provisions_sweep_failed")
            await self._sleep(provisions.POLL_SECONDS)

    async def _feishu_app_scopes_loop(self) -> None:
        """管理员在私聊卡片上点了「补齐权限」：替他取回飞书确认结果并写回卡片。"""
        from coreman.core.feishu_apps import scope_prompt

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    await scope_prompt.sweep(self._factory, self._cipher)
            except Exception:
                self._log.exception("feishu_app_scopes_sweep_failed")
            await self._sleep(scope_prompt.POLL_SECONDS)

    async def _wecom_personal_loop(self) -> None:
        """企业微信个人授权：替离开页面的本人取回扫码结果，并在授权估计到期前提醒本人。"""
        from coreman.core.chat.openuserid import OpenUseridResolver
        from coreman.core.wecom_personal import binding, reminders

        resolver = OpenUseridResolver(self._factory, self._cipher)
        base_url = get_settings().public_base_url
        next_reminder = 0.0
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    await binding.sweep(self._factory, self._cipher, resolver)
                    if asyncio.get_running_loop().time() >= next_reminder:
                        next_reminder = asyncio.get_running_loop().time() + 600
                        sent = await reminders.remind(self._factory, base_url)
                        if sent:
                            self._log.info("wecom_personal_reminders_sent", count=sent)
            except Exception:
                self._log.exception("wecom_personal_sweep_failed")
            await self._sleep(binding.POLL_SECONDS)

    async def _workspace_copies_loop(self) -> None:
        """员工换走之后留在原节点上的旧副本：到期瘦身、删除（见 stale_copies）。"""
        from coreman.core.bots import stale_copies

        while not self._stop.is_set():
            try:
                if self.is_leader:
                    counts = await stale_copies.tick(self._factory, self._cipher, datetime.now(UTC))
                    hits = {key: value for key, value in counts.items() if value}
                    if hits:
                        self._log.info("workspace_copies_tick", **hits)
            except Exception:
                self._log.exception("workspace_copies_tick_failed")
            await self._sleep(WORKSPACE_COPIES_CHECK_SECONDS)

    async def _objects_loop(self) -> None:
        from coreman.core.object_store import object_store

        cfg = get_settings()
        stores = [object_store(cfg, "local")]
        if cfg.s3_bucket and cfg.s3_access_key and cfg.s3_secret_key:
            stores.append(object_store(cfg, "s3"))
        while not self._stop.is_set():
            try:
                if self.is_leader:
                    for store in stores:
                        async with self._factory() as session:
                            count = await store.cleanup(session, datetime.now(UTC))
                            await session.commit()
                            if count:
                                self._log.info("objects_cleaned", count=count)
                    if len(stores) > 1:
                        from coreman.core import session_states, workspace_archives

                        async with self._factory() as session:
                            count = await workspace_archives.sweep(session, cfg, datetime.now(UTC))
                            await session.commit()
                            if count:
                                self._log.info("workspace_archive_uploads_aborted", count=count)
                        async with self._factory() as session:
                            await session_states.sweep(session, datetime.now(UTC))
                            await session.commit()
            except Exception:
                self._log.exception("objects_cleanup_failed")
            await self._sleep(60)
