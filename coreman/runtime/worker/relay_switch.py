"""relay_switch 任务处理器：切换运行时的后台作业。

五个来源：限流切换卡片（card_actions._ratelimit 只负责在 5 秒内把卡收掉，结论回到聊天）、
管理台的切换（载荷 origin=admin，管理台轮询任务状态，结论记在任务 result 里）、额度用完时
平台自己排的切换（载荷 origin=auto，不往聊天里发回执，结论记进自动切换记录；员工所在的节点断了、
平台替他换一台的也是这种）、管理员迁出节点时排的（载荷 origin=evacuate，同一台节点的一个一个做，
结论同样记进自动切换记录），以及调度员替人排的（载荷 origin=dispatcher，结论记进自动切换记录并
回写确认卡）。
都不要求员工空闲：先隔离，等手上这一轮结束再迁移。作业中途没了由 reaper 解除隔离（绑定不变）。

任务终态一律 succeeded：切换被规则挡下（权限没了、目标实例被下线）是业务结论，不是可重试
的故障——重试一百次结论也一样，只会把同一句失败回执刷进聊天。结论以回执的形式告诉用户。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act, evacuate, workspace_restore
from coreman.core.bots.switch_relay import SwitchError, switch_relay
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import outbox, tasks
from coreman.core.chat import interactions
from coreman.core.chat.identity import resolve_speaker
from coreman.core.db.models import Bot, BotMember, RelayServer, Task, User
from coreman.core.i18n.messages import msg
from coreman.core.work_tasks import wakeups
from coreman.runtime.worker import switch_watch
from coreman.runtime.worker.context import TaskContext


class RelaySwitchHandler:
    """按载荷里的目标实例改绑；卡片来源的把结果回给聊天，管理台来源的写进任务 result。"""

    kind = "relay_switch"

    async def run(self, ctx: TaskContext) -> None:
        p: dict[str, Any] = dict(ctx.task.payload or {})
        current, target_name = str(p.get("current_name") or ""), str(p.get("target_name") or "")
        chat_id = str(p.get("chat_id") or "")
        async with ctx.session_factory() as session:
            bot = await session.get(Bot, ctx.task.bot_id)
            if bot is None:
                await tasks.finish(
                    session, ctx.task.id, status="cancelled", error_code="bot_missing"
                )
                await session.commit()
                return
            user = await self._actor(session, bot, p, ctx)
            target = (
                await session.get(RelayServer, uuid.UUID(str(p["target_relay_server_id"])))
                if p.get("target_relay_server_id")
                else None
            )
            member_ids = set(
                (await session.execute(select(BotMember.user_id).where(BotMember.bot_id == bot.id)))
                .scalars()
                .all()
            )
            admin = p.get("origin") == "admin"
            auto = p.get("origin") == "auto"
            # 管理员迁出节点时排的（见 core/bots/evacuate.py）：按那位管理员的身份换，不发回执，
            # 结论和自动切换的一样记进自动切换记录。
            evacuating = p.get("origin") == evacuate.ORIGIN
            # 调度员替人排的（见 core/work_tasks/runtime_switch.py）：按那位成员的身份、载荷里的
            # 模型换，不发回执，结论记进自动切换记录并回写确认卡。不按节点排队。
            dispatching = p.get("origin") == auto_switch.DISPATCHER_ORIGIN
            recorded = auto or evacuating or dispatching
            # 员工所在的节点断了排的（见 core/work_tasks/failover.py）：原节点连不上，用目标上他
            # 现成的目录和平台存的记忆。
            failing_over = (
                auto and (p.get("auto") or {}).get("trigger") == auto_switch.NODE_OFFLINE_TRIGGER
            )
            if (
                evacuating
                and await evacuate.ahead(session, ctx.task.id, p)
                and not await evacuate.expired(
                    session, ctx.task.id, p, datetime.now(UTC), attempts=ctx.task.attempts
                )
            ):
                # 同一台节点迁出的作业一个一个做：前面的还没结束，放回队列过一会儿再看。这期间
                # 员工没有被隔离，照常工作。放不回去的是刚被请求取消的，按取消收尾。
                if not await tasks.defer(session, ctx.task.id, seconds=evacuate.QUEUE_POLL_SECONDS):
                    code, said = tasks.cancel_outcome(ctx.cancel_reason)
                    if await tasks.finish(
                        session,
                        ctx.task.id,
                        status="cancelled",
                        error_code=code,
                        error_message=said,
                        bot_id=ctx.task.bot_id,
                        only_active=True,
                    ):
                        await evacuate.closed_early(
                            session,
                            bot,
                            p,
                            error=evacuate.CANCELLED_WHILE_QUEUED,
                            skipped=True,
                            now=datetime.now(UTC),
                        )
                await session.commit()
                return
            # 迁出的作业从这里才真正开始做：记录里的耗时不算排队的时间。
            started_at = datetime.now(UTC) if evacuating or dispatching else None
            outcome: dict[str, Any]
            # 要记进自动切换记录的结论（自动排的、迁出的作业）：任务结束时还归这个 worker 才记。
            record: dict[str, Any] | None = None
            # 迁出的员工此刻的账号还能用（`evacuate.recheck` 的结论）：先预同步。
            working = False
            try:
                if user is None:
                    # 认不出人就当没权限：切换是写操作，宁可让用户去管理台。
                    raise SwitchError(403, msg("relay_switch_forbidden", ctx.locale))
                if auto:
                    # 平台自己排的：排队这段时间情况可能变了，动手前再看一眼还用不用换。
                    await auto_switch_act.recheck(
                        session, ctx.settings_store, bot, p, datetime.now(UTC)
                    )
                elif evacuating or dispatching:
                    # 人要的切换：不看全平台档位和员工自己的设置，只看员工还在原处、目标还能去。
                    working = await evacuate.recheck(
                        session, bot, p, datetime.now(UTC), task_id=ctx.task.id
                    )
                place = None
                if failing_over and target is not None:
                    place = await workspace_restore.find(session, bot, target)
                    if place is None:
                        raise auto_switch_act.Superseded("目标上已经没有他的工作目录了")
                # 不要求员工空闲：隔离后等已在跑的这一轮结束（用户定：默认等它跑完）。
                # 切换期间告诉排着消息的人换到哪一步了。
                async with switch_watch.telling(ctx):
                    result = await switch_relay(
                        session,
                        bot=bot,
                        target=target,
                        model=p.get("model") if admin or dispatching else None,
                        actor=user,
                        member_ids=member_ids,
                        ip=p.get("ip") if admin or evacuating else None,
                        cipher=ctx.cipher,
                        workspace_mode=p.get("workspace_mode") or "copy",
                        target_directory=p.get("target_directory") if admin else None,
                        allow_stored_memory=failing_over
                        or (bool(p.get("allow_stored_memory")) and admin),
                        drain=True,
                        cancelled=ctx.cancel_event,
                        automatic=auto,
                        # 管理台发起的切换、迁出时账号还能用的员工：员工还在正常干活，隔离之前先同步
                        # 一遍文件。额度引发的（限流卡片、自动切换）不做：那时员工已经干不了活，
                        # 一开始就隔离。
                        presync=admin or working,
                        # 迁出是为了让原节点可以停：不走只改绑定那条把轮次和会话留在原节点上的路。
                        allow_rebind=not evacuating,
                        place=place,
                    )
            except SwitchError as exc:
                outcome = {
                    "ok": False,
                    "status": exc.status,
                    "code": exc.code,
                    "message": exc.message,
                }
                detail = (
                    msg("relay_switch_forbidden", ctx.locale) if exc.status == 403 else exc.message
                )
                text = msg(
                    "relay_switch_failed",
                    ctx.locale,
                    current=current,
                    target=target_name,
                    detail=detail,
                )
                ctx.log.info("relay_switch_failed", status=exc.status)
                if recorded:
                    record = {
                        "old_model": bot.model,
                        "new_model": None,
                        "error": exc.message,
                        "skipped": isinstance(exc, auto_switch_act.Superseded),
                    }
            except Exception as exc:
                # 中途未预期的异常：绑定没改，解除迁移隔离，员工继续在原运行时上工作。
                await session.rollback()
                # 只有管理台发起的后台切换和迁出节点的作业会做预同步：别的作业不碰它的进度。
                # 回滚之后 bot 的属性都过期了（异步会话里再读会出错）：用作业里的员工编号。
                await release_fence(
                    session,
                    ctx.task.bot_id,
                    "切换中断，原绑定已保留，请重试",
                    presync=admin or evacuating or dispatching,
                )
                if recorded:
                    # 已经被看护收走（记过一条「作业中断」）的不再记。回滚之后原来的 bot 已过期：
                    # 按作业里的员工编号重新取。
                    lost = await session.scalar(
                        select(Task.id).where(
                            Task.id == ctx.task.id, Task.status.not_in(tasks.ACTIVE)
                        )
                    )
                    current_bot = await session.get(Bot, ctx.task.bot_id)
                    if lost is None and current_bot is not None:
                        await auto_switch_act.relay_done(
                            session,
                            current_bot,
                            p,
                            old_model=None,
                            new_model=None,
                            error=f"切换中断：{type(exc).__name__}",
                            now=datetime.now(UTC),
                            started_at=started_at,
                        )
                await session.commit()
                raise
            else:
                outcome = {
                    "ok": True,
                    "old_relay_id": str(result.old_relay_id) if result.old_relay_id else None,
                    "new_relay_id": str(result.new_relay_id),
                    "old_model": result.old_model,
                    "new_model": result.new_model,
                    "memory_status": result.memory_status,
                }
                if result.rebind:
                    # 只改绑定：没有隔离、没有等待，管理台与命令行据此说明。
                    outcome["rebind"] = True
                lost = result.sessions_total - result.sessions_native
                text = msg(
                    "relay_switch_ok",
                    ctx.locale,
                    current=current,
                    target=target_name,
                    detail=msg("relay_switch_detail", ctx.locale, model=result.new_model),
                    context=(
                        msg("relay_switch_context_partial", ctx.locale, n=lost)
                        if lost > 0
                        else msg("relay_switch_context_kept", ctx.locale)
                    ),
                )
                ctx.log.info(
                    "relay_switch_done", new_relay=str(result.new_relay_id), model=result.new_model
                )
                if recorded:
                    # 不发回执：模型没变时使用者无感；模型变了的，各会话下一条回复末尾说一句
                    # （迁出节点的不说，见 relay_done）。
                    record = {
                        "old_model": result.old_model,
                        "new_model": result.new_model,
                        "error": None,
                        "rebind": result.rebind,
                    }
                # 换好了：这位员工等额度而排着的消息、停着的任务不用等到原定时间了。
                await tasks.wake_quota_waiters(session, bot_id=bot.id)
                await wakeups.quota_restored(session, datetime.now(UTC), bot_id=bot.id)
            if chat_id:
                await outbox.add(
                    session,
                    bot_id=bot.id,
                    platform=bot.platform,
                    kind="send",
                    dedupe_key=f"{ctx.task.id}:send:switch",
                    target={"chat_id": chat_id},
                    payload={"markdown": text},
                )
            if p.get("state_id"):
                # 这轮卡片到此为止：状态留着只会让用户再点一次旧卡又排一个切换任务。
                await interactions.remove(session, uuid.UUID(str(p["state_id"])))
            # 只在任务还归这个 worker 时写终态：卡住期间被看护收走的（已按失败结束、记过一条
            # 「作业中断」）不改回成功，也不再记第二条。
            finished = await tasks.finish(
                session,
                ctx.task.id,
                status="succeeded",
                result=outcome,
                bot_id=ctx.task.bot_id,
                only_active=True,
            )
            if not finished and outcome.get("ok"):
                # 被看护当成进程没了收走之后，这个进程还是把切换做完了：绑定已经换了。任务终态与
                # 自动切换记录都改成实际结果，换掉看护记的那条「作业中断」。
                finished = await tasks.finish(
                    session,
                    ctx.task.id,
                    status="succeeded",
                    result=outcome,
                    bot_id=ctx.task.bot_id,
                    only_lost=True,
                )
                if finished and record is not None:
                    await evacuate.drop_reaped(session, bot.id, p)
            if finished and record is not None:
                await auto_switch_act.relay_done(
                    session, bot, p, now=datetime.now(UTC), started_at=started_at, **record
                )
            await session.commit()

    async def _actor(
        self, session: AsyncSession, bot: Bot, p: dict[str, Any], ctx: TaskContext
    ) -> User | None:
        """执行人：优先用卡片状态里记下的 user_id，没有就按平台 id 现解析一次。"""
        if p.get("user_id"):
            return await session.get(User, uuid.UUID(str(p["user_id"])))
        speaker = await resolve_speaker(
            session,
            platform=bot.platform,
            platform_user_id=str(p.get("platform_user_id") or ""),
            resolver=ctx.openuserid,
        )
        return await session.get(User, speaker.user_id) if speaker.user_id else None
